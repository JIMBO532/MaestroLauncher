"""The Skin panel: the account's own skin, and the saved ones (mixed into gui_web.app.Api).

The page knows a saved skin by its id, name, model and picture, never by a
path. Every call that changes something answers with the new list. Putting one
on is the same job as uploading a picked file, see ``Api._upload_skin_worker``.
The capes the account owns are here too; they come from Minecraft every time.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import logging
import time
from pathlib import Path
from typing import Callable, Optional

import webview
from PIL import Image

from core import accounts, skinlibrary, skins
from core.accounts import AccountNeedsSignIn
from core.auth import Account, AuthError
from core.skins import InvalidSkin, SkinError
from gui_web.api_extra import BUSY_MESSAGE, UNEXPECTED

LOG = logging.getLogger("maestro.skins")

_MAX_DATA_URL = skins.MAX_SKIN_BYTES * 4 // 3 + 200


def _model(png: bytes) -> str:
    """Slim skins leave the last columns of the arm empty. Raises InvalidSkin when the picture is broken."""
    try:
        with Image.open(io.BytesIO(png), formats=("PNG",)) as image:
            pixels = image.convert("RGBA")
    except (OSError, SyntaxError, ValueError, EOFError) as exc:
        raise InvalidSkin("That picture is damaged. Choose another PNG.") from exc
    return "slim" if pixels.height == 64 and pixels.getpixel((55, 20))[3] == 0 else "classic"


class SkinsApi:
    """Mixed into app.Api."""

    # What the signed-in account wears, once known: (uuid, picture, model). No picture is
    # Minecraft's default skin; no model means that only the copy on this PC could be read.
    _worn: Optional[tuple[str, Optional[bytes], Optional[str]]] = None
    _skin_turn = 0  # Only the newest look at the account may say which capes it has.

    def _worn_now(self) -> tuple[Optional[bytes], Optional[str], str]:
        """(picture, model, player name) of the account signed in now."""
        with self._folder_lock:
            account, worn = self._account, self._worn
        if account is None or worn is None or worn[0] != account.uuid:
            return None, None, account.username if account else ""
        return worn[1], worn[2], account.username

    def _saved_answer(self, act: Optional[Callable[[Path], Optional[str]]] = None) -> dict:
        """Do ``act`` in the library, then answer with everything in it. ``act`` returns the id to point at."""
        app = self._x_app()
        try:
            folder = app.skins_library_dir()
            chosen = act(folder) if act else None
            saved = skinlibrary.list_skins(folder)
            png, model, _name = self._worn_now()
            sha = hashlib.sha256(png).hexdigest() if png else ""
            active = skinlibrary.find_worn(saved, sha, model)
            shown = []
            for skin in saved:
                try:
                    image = app._png_data_url(skinlibrary.skin_png(folder, skin.id))
                except SkinError:
                    continue  # Gone since the list was read.
                shown.append({"id": skin.id, "name": skin.name, "variant": skin.variant, "image": image, "active": skin == active})
            answer = {"ok": True, "skins": shown, "canSave": bool(png) and skinlibrary.find_worn(saved, sha, None) is None}
            return {**answer, "id": chosen} if chosen else answer
        except SkinError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.exception("The saved skins could not be read or changed")
            return {"ok": False, "error": UNEXPECTED.format(detail=exc)}

    def _pick_skin(self) -> tuple[Optional[dict], str, bytes]:
        """Ask for a skin file. (what to answer instead, file name, picture)"""
        if self._window is None:
            return {"ok": False, "error": "window not ready"}, "", b""
        try:
            selection = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=(self._x_app().LANGUAGE.text("Minecraft skins (*.png)"),),
            )
        except Exception as exc:  # noqa: BLE001 -- native dialog can fail for reasons outside our control
            return {"ok": False, "error": f"Could not open the file picker: {exc}"}, "", b""
        if not selection:
            return {"ok": False, "cancelled": True}, "", b""
        path = Path(selection[0])
        try:
            skins.validate_skin_png(path)
            data = path.read_bytes()
            skins.validate_skin_png(data)
        except InvalidSkin as exc:
            return {"ok": False, "error": f"{exc} Pick another file."}, "", b""
        except OSError as exc:
            return {"ok": False, "error": f"Could not read {path.name} ({exc.strerror or exc}). Pick another file."}, "", b""
        return None, path.name, data

    def saved_skins(self) -> dict:
        return self._saved_answer()

    def add_saved_skin(self) -> dict:
        """Choose a PNG and save it, without wearing it."""
        refusal, name, png = self._pick_skin()
        return refusal or self._add_saved(name, png)

    def add_saved_skin_data(self, name: str, data_url: str) -> dict:
        """The same for a dropped file, which reaches the page as bytes and never as a path."""
        if not isinstance(name, str) or not isinstance(data_url, str) or not data_url.startswith("data:"):
            return {"ok": False, "error": "That file could not be read. Choose another PNG."}
        if len(data_url) > _MAX_DATA_URL:
            return {"ok": False, "error": "That file is too big for a skin. Choose a 64x64 PNG."}
        try:
            png = base64.b64decode(data_url.partition(",")[2], validate=True)
        except (ValueError, binascii.Error):
            return {"ok": False, "error": "That file could not be read. Choose another PNG."}
        return self._add_saved(name, png)

    def _add_saved(self, file_name: str, png: bytes) -> dict:
        def add(folder: Path) -> str:
            skins.validate_skin_png(png)
            return skinlibrary.add_skin(folder, png, skinlibrary.name_from_file(file_name), _model(png)).id

        return self._saved_answer(add)

    def save_current_skin(self) -> dict:
        """Keep what the account wears now, under the player's name."""
        png, model, name = self._worn_now()
        if not png:
            return {"ok": False, "error": "There is no skin of yours to save yet. Reopen Skin and try again."}
        return self._saved_answer(lambda folder: skinlibrary.add_skin(folder, png, name, model or _model(png)).id)

    def rename_saved_skin(self, skin_id: str, name: str) -> dict:
        return self._saved_answer(lambda folder: skinlibrary.rename_skin(folder, skin_id, name).id)

    def set_saved_skin_variant(self, skin_id: str, variant: str) -> dict:
        return self._saved_answer(lambda folder: skinlibrary.set_variant(folder, skin_id, variant).id)

    def delete_saved_skin(self, skin_id: str) -> dict:
        try:
            saved = skinlibrary.list_skins(self._x_app().skins_library_dir())
        except SkinError as exc:
            return {"ok": False, "error": str(exc)}
        name = next((skin.name for skin in saved if skin.id == skin_id), None)
        if name is not None and not self._confirm(
            "Delete skin",
            f"Delete {name}?\n\nThe saved skin goes to the Recycle Bin. What you wear in Minecraft does not change.",
            needed=True,
        ):
            return {"ok": False, "cancelled": True}
        return self._saved_answer(lambda folder: skinlibrary.delete_skin(folder, skin_id))

    def use_saved_skin(self, skin_id: str) -> dict:
        """Upload a saved skin to the account that is signed in now."""
        folder = self._x_app().skins_library_dir()
        try:
            png = skinlibrary.skin_png(folder, skin_id)
            skin = next(skin for skin in skinlibrary.list_skins(folder) if skin.id == skin_id)
        except (SkinError, StopIteration) as exc:
            return {"ok": False, "error": str(exc) or "That skin is not in your saved skins any more."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        with self._folder_lock:
            account, generation = self._account, self._folder_generation
        if account is None or self._restoring:
            self._release()
            return {"ok": False, "error": "Sign in first, then choose your skin."}
        return self._start_job("maestro-skin-upload", self._upload_skin_worker,
                               account.uuid, generation, png, skin.variant, skin.id, skin.name)

    def _keep_uploaded(self, uuid: str, generation: int, png: bytes, variant: str, saved_id: str, name: str,
                       profile: Optional[skins.Profile]) -> str:
        """After an upload: save the skin, or remember that it was used. Returns what the player should know."""
        app = self._x_app()
        served = None
        if profile is not None and profile.active_skin_url:
            try:
                served = skins.fetch_skin_png(profile.active_skin_url, app.skins_cache_dir(), uuid, offline_copy=False)
            except SkinError as exc:
                LOG.warning("The uploaded skin could not be downloaded again: %s", exc)
        with self._folder_lock:
            if self._skin_current(uuid, generation):
                self._worn = (uuid, served or png, variant)
        try:
            folder = app.skins_library_dir()
            if saved_id:
                skinlibrary.mark_used(folder, saved_id, served)
                return ""
            skin = skinlibrary.add_skin(folder, png, name, variant)
            if skin.variant != variant:
                skinlibrary.set_variant(folder, skin.id, variant)
            skinlibrary.mark_used(folder, skin.id, served)
        except Exception as exc:  # noqa: BLE001 -- the upload itself worked
            LOG.warning("The uploaded skin was not kept: %s", exc)
            if not saved_id:
                return f"Your skin changed, but it was not added to your saved skins. {exc}"
        return ""

    # -- capes ----------------------------------------------------------------

    def _send_capes(self, uuid: str, generation: int, turn: int, capes: tuple[skins.Cape, ...]) -> None:
        """Show the capes of ``uuid``. After the skin itself, since each picture is a download the first time."""
        app, shown = self._x_app(), []
        for cape in capes:
            try:
                image = app._png_data_url(skins.fetch_cape_png(cape, app.skins_cache_dir() / "capes"))
            except Exception as exc:  # noqa: BLE001 -- the name of the cape is enough to choose it
                LOG.warning("The picture of a cape could not be downloaded: %s", exc)
                image = None
            shown.append({"id": cape.id, "alias": cape.alias, "active": cape.state == "ACTIVE", "image": image})
        with self._folder_lock:
            if self._skin_current(uuid, generation) and turn == self._skin_turn:
                self._push("skins", "onCapes", {"uuid": uuid, "capes": shown})

    def set_cape(self, uuid: str, cape_id: str) -> dict:
        """Wear a cape, or none with an empty id. ``uuid`` is the account the page shows: no other one is changed."""
        if not isinstance(cape_id, str):
            return {"ok": False, "error": "Choose one of your capes first."}
        if not self._claim():
            return {"ok": False, "error": BUSY_MESSAGE}
        with self._folder_lock:
            account, generation = self._account, self._folder_generation
        if account is None or self._restoring or account.uuid != uuid:
            self._release()
            return {"ok": False, "error": "The account changed. Reopen Skin and try again."}
        return self._start_job("maestro-cape", self._cape_worker, account.uuid, generation, cape_id)

    def _cape_worker(self, uuid: str, generation: int, cape_id: str) -> None:
        self._status("Changing your cape…")
        try:
            skins.set_cape_with_refresh(
                lambda: self._live_token(uuid, generation),
                lambda: self._renew_for(uuid, generation).access_token,
                uuid,
                cape_id or None,
            )
        except Exception as exc:  # noqa: BLE001 -- sorted into plain words below
            message = self._cape_error(exc)
            self._push("skins", "onCape", {"uuid": uuid, "ok": False, "error": message})
            self._failed(message)
            return
        self._push("skins", "onCape", {"uuid": uuid, "ok": True, "cape": cape_id})
        self._result("Cape changed. It can take a minute to show up in game and for other players." if cape_id
                     else "You wear no cape now. It can take a minute to show up in game and for other players.")
        self.get_skin()

    def _cape_error(self, exc: BaseException) -> str:
        if isinstance(exc, skins.SkinRateLimited):
            return "Minecraft says too many changes. Wait a minute, then try again."
        if isinstance(exc, skins.SkinOffline) or (isinstance(exc, AuthError) and self._x_app()._is_network_failure(exc)):
            return "You're offline, so the cape could not be changed. Connect to the internet, then try again."
        if isinstance(exc, AccountNeedsSignIn):
            return f"{exc} Click your name at the top right to sign in again, then change your cape."
        if isinstance(exc, AuthError):
            return f"The cape could not be changed: {exc}"
        LOG.error("Changing the cape failed unexpectedly: %r", exc)
        return "The cape could not be changed. Try again in a moment."

    # -- skins ----------------------------------------------------------------

    def _renew_for(self, uuid: str, generation: int) -> Account:
        """A fresh login for ``uuid``, kept as the live session if it still is."""
        client_id = self._x_app()._client_id()
        if client_id is None:
            raise AuthError("There is no Azure client ID to renew the login with. See PLAN.md M0.")
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                raise AuthError("The account changed. Reopen Skin and try again.")
            directory = self._directory
        fresh = accounts.ensure_fresh(client_id, directory, uuid)
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                raise AuthError("The account changed. Reopen Skin and try again.")
            self._set_account(fresh)
        return fresh

    def _skin_current(self, uuid: str, generation: int) -> bool:
        return (generation == self._folder_generation and self._account is not None
                and self._account.uuid == uuid)

    def _live_token(self, uuid: str, generation: int) -> str:
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                raise AuthError("The account changed. Reopen Skin and try again.")
            account = self._account
            obtained = self._account_obtained
        if (
            account is not None
            and account.uuid == uuid
            and account.access_token
            and account.access_token != self._x_app().OFFLINE_ACCESS_TOKEN
        ):
            if obtained is None or time.monotonic() - obtained <= self._x_app().ACCESS_TOKEN_MAX_AGE_S:
                return account.access_token
        return self._renew_for(uuid, generation).access_token

    def get_skin(self) -> dict:
        """Load the active account's skin and cape for the Skin panel."""
        with self._folder_lock:
            account = self._account
            generation = self._folder_generation
            self._skin_turn += 1
            turn = self._skin_turn
        if account is None:
            return {"ok": False, "error": "Sign in first to see your skin."}
        return self._spawn("maestro-skin", self._skin_worker, account.uuid, account.username, generation, turn)

    def _skin_worker(self, uuid: str, username: str, generation: int, turn: int) -> None:
        capes: tuple[skins.Cape, ...] = ()
        try:
            event = "onProfile"
            payload, capes = self._load_skin(uuid, username, generation)
        except Exception:
            LOG.exception("Loading the skin failed unexpectedly")
            event = "onError"
            payload = "Could not load your skin. Close the panel and try again."
        with self._folder_lock:
            if self._skin_current(uuid, generation) and turn == self._skin_turn:
                if event == "onProfile":
                    picture = payload["skin"] and base64.b64decode(payload["skin"].partition(",")[2])
                    self._worn = (uuid, picture, payload["variant"])
                self._push("skins", event, payload)
                self._push_accounts(self._directory)
        self._send_capes(uuid, generation, turn, capes)

    def _load_skin(self, uuid: str, username: str, generation: int) -> tuple[dict, tuple[skins.Cape, ...]]:
        """What the panel shows, and the capes the account owns (none when Minecraft could not be asked)."""
        cache = self._x_app().skins_cache_dir()

        def cached(note: str, offline: bool = True) -> tuple[dict, tuple[skins.Cape, ...]]:
            png = skins.load_cached_skin(cache, uuid)
            cape = skins.load_cached_skin(cache / "capes", uuid)
            if png is None:
                note += " There is no copy of your skin saved on this PC yet."
            return {
                "uuid": uuid,
                "username": username,
                "variant": None,
                "skin": self._x_app()._png_data_url(png),
                "cape": self._x_app()._png_data_url(cape),
                "offline": offline,
                "note": note,
            }, ()

        offline_note = "You're offline, so this is the copy saved on this PC."
        try:
            token = self._live_token(uuid, generation)
            try:
                profile = skins.get_profile(token)
            except skins.SkinAuthExpired:
                profile = skins.get_profile(self._renew_for(uuid, generation).access_token)
            if not skins.same_player(profile.uuid, uuid):
                raise AuthError("This is a different Minecraft account. Sign in to the selected account and try again.")
        except AccountNeedsSignIn as exc:
            return cached(f"{exc} Click your name at the top right to sign in again.", offline=False)
        except skins.SkinOffline:
            return cached(offline_note)
        except AuthError as exc:
            if self._x_app()._is_network_failure(exc):
                return cached(offline_note)
            return cached(str(exc), offline=False)

        skin_png: Optional[bytes] = None
        note: Optional[str] = None
        if profile.active_skin_url:
            try:
                skin_png = skins.fetch_skin_png(profile.active_skin_url, cache, uuid)
            except skins.SkinError as exc:
                note = f"Could not download your skin image: {exc}"
        else:
            note = "You are using Minecraft's default skin."
        cape_png: Optional[bytes] = None
        if profile.active_cape_url:
            try:
                cape_png = skins.fetch_skin_png(profile.active_cape_url, cache / "capes", uuid)
            except skins.SkinError:
                LOG.warning("Could not download the cape for %s", profile.name)
        else:
            skins.forget_cached_skin(cache / "capes", uuid)  # Or it would come back when offline.
        return {
            "uuid": uuid,
            "username": profile.name or username,
            "variant": (profile.active_variant or "CLASSIC").lower(),
            "skin": self._x_app()._png_data_url(skin_png),
            "cape": self._x_app()._png_data_url(cape_png),
            "offline": False,
            "note": note,
        }, profile.capes

    def pick_skin_file(self) -> dict:
        """Choose a skin PNG, check it, and hand back a preview. Nothing is
        uploaded until Upload; the picked bytes stay here, not in the page."""
        if self._window is None:
            return {"ok": False, "error": "window not ready"}
        with self._folder_lock:
            if self._account is None:
                return {"ok": False, "error": "Sign in first, then choose your skin."}
            uuid, generation = self._account.uuid, self._folder_generation
        refusal, name, data = self._pick_skin()
        if refusal:
            return refusal
        width, height = skins.validate_skin_png(data)
        with self._folder_lock:
            if not self._skin_current(uuid, generation):
                return {"ok": False, "error": "The account changed. Choose your skin again."}
            self._pending_skin, self._pending_skin_name = data, skinlibrary.name_from_file(name)
        return {"ok": True, "name": name, "width": width, "height": height, "dataUrl": self._x_app()._png_data_url(data)}

    def upload_skin(self, variant: str) -> dict:
        """Upload the picked skin to the active account as Classic or Slim."""
        if variant not in skins.VARIANTS:
            return {"ok": False, "error": 'Pick a model first: "Classic" or "Slim".'}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running. Wait for it, then click Upload again."}
        with self._folder_lock:
            png, name = self._pending_skin, self._pending_skin_name
            account, generation = self._account, self._folder_generation
        if account is None or png is None or self._restoring:
            self._release()
            return {"ok": False, "error": "Check the active account and choose a skin file first."}
        return self._start_job(
            "maestro-skin-upload", self._upload_skin_worker, account.uuid, generation, png, variant, "", name
        )

    def _upload_skin_worker(self, uuid: str, generation: int, png: bytes, variant: str, saved_id: str, name: str) -> None:
        """Put a skin on the account ``uuid`` and on no other. ``saved_id`` is set when it is a saved skin."""
        self._status("Uploading your skin to Minecraft...")
        try:
            profile = skins.upload_skin_with_refresh(
                lambda: self._live_token(uuid, generation),
                lambda: self._renew_for(uuid, generation).access_token,
                png,
                variant,
            )
        except Exception as exc:  # noqa: BLE001 -- sorted into plain words below
            message = self._skin_error(exc)
            self._push("skins", "onUploadFailed", message)
            self._failed(message)
            return
        with self._folder_lock:
            if self._pending_skin is png:
                self._pending_skin = None
        warning = self._keep_uploaded(uuid, generation, png, variant, saved_id, name, profile)
        self._result("Skin changed. It can take a minute to show up in game and for other players.")
        if warning:
            self._notice(warning)
        self._push("skins", "onUploaded", {"uuid": uuid})
        refreshed = self.get_skin()
        if not refreshed["ok"]:
            self._push("skins", "onError", refreshed["error"])

    def _skin_error(self, exc: BaseException) -> str:
        if isinstance(exc, skins.SkinRateLimited):
            return "Minecraft says too many skin changes. Wait a minute, then try again."
        if isinstance(exc, skins.InvalidSkin):
            return f"{exc} Choose another skin."
        if isinstance(exc, skins.SkinOffline) or (isinstance(exc, AuthError) and self._x_app()._is_network_failure(exc)):
            return "You're offline, so the skin could not be uploaded. Connect to the internet, then try again."
        if isinstance(exc, AccountNeedsSignIn):
            return f"{exc} Click your name at the top right to sign in again, then change your skin."
        if isinstance(exc, AuthError):
            return f"The skin could not be uploaded: {exc}"
        LOG.error("Uploading the skin failed unexpectedly: %r", exc)
        return f"The skin could not be uploaded ({exc}). Try again in a moment."
