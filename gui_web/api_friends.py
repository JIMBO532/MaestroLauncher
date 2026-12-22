"""The Friends tab's half of the page API. Mixed into ``Api``.

Everything about friends lives in ``core.friends``; this tells it who is signed in
and what is running, and hands its state to the page. The page names the account
it was showing with every call, so a click that lands just after an account switch
is refused instead of acting for the wrong player.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional

from core import instances, launch
from core.friends import MULTIPLAYER, Activity, FriendsError, FriendsService, LogFollower, match_version

LOG = logging.getLogger("maestro.friends")

# The address "npx wrangler deploy" prints (see backend/wrangler.toml). Nothing
# contacts it until the player turns Friends on. If it is empty, the tab says
# Friends is not available.
SERVICE_URL = "https://maestro-friends.maestrolauncher.workers.dev"

PACK_PREFIX = "pack:"


def service_url() -> str:
    """MAESTRO_FRIENDS_URL overrides the address, for development only."""
    return os.environ.get("MAESTRO_FRIENDS_URL", "").strip() or SERVICE_URL


class _Launched:
    """The game this launcher started: whose it is, what it is, where it is."""

    def __init__(
        self, game: launch.RunningGame, uuid: str, version: str, loader: str, pack: str,
        join: Optional[tuple[str, int]],
    ) -> None:
        self.game, self.uuid = game, uuid
        self.version, self.loader, self.pack = version, loader, pack
        self.log = LogFollower(game.log_path, join)


class FriendsApi:
    """Uses Api's ``_push``, ``_confirm``, ``_game_running``, ``_x_app``,
    ``_x_installed_packs`` and ``extra_version_choices``."""

    _f_launched: Optional[_Launched] = None

    def _friends_init(self) -> None:
        self._friends = FriendsService(
            self._x_data_dir, service_url(), self._friends_activity,
            lambda state: self._push("friends", "onState", state),
        )

    def _friends_close(self) -> None:
        """The window closed: tell friends now rather than after the timeout."""
        self._friends.stop()

    def _friends_launched(
        self, game: launch.RunningGame, uuid: str, version: str, variant: str, directory: Path,
        join: Optional[tuple[str, int]],
    ) -> None:
        """Remember what was just started. Never a reason for Play to fail."""
        try:
            loader, pack = variant, ""
            if instances.is_named(variant):
                loader = instances.get(directory, variant).loader
            elif variant.startswith(PACK_PREFIX):
                found = self._x_installed_packs(directory).get(variant[len(PACK_PREFIX):])
                loader = "modpack"
                version, pack = (found.minecraft_version, found.project_id or "") if found else ("", "")
            self._f_launched = _Launched(game, uuid, version, loader, pack, join)
        except Exception as exc:  # noqa: BLE001
            self._f_launched = None
            LOG.warning("Could not note the running game for friends (%s).", type(exc).__name__)

    def _friends_activity(self, uuid: str) -> Activity:
        """What ``uuid`` is doing. A game another account started is not theirs."""
        launched = self._f_launched
        if launched is None or launched.uuid != uuid:
            return Activity()
        if self._game is not launched.game or not self._game_running():
            return Activity()
        launched.log.poll()
        host, port = launched.log.server or (None, None)
        return Activity(launched.log.kind, launched.version, launched.loader, launched.pack, host, port)

    @staticmethod
    def _friends_answer(action: Callable[[], dict]) -> dict:
        try:
            return {"ok": True, "state": action()}
        except FriendsError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.warning("A friends action failed (%s).", type(exc).__name__)
            return {"ok": False, "error": "Something went wrong. Try again in a moment."}

    # -- called by the page ------------------------------------------------------

    def friends_open(self) -> dict:
        """The tab was opened: what is known now, with a fresh look on its way."""
        self._friends.refresh()
        return self._friends_answer(self._friends.state)

    def friends_set_enabled(self, uuid: str, enabled: bool) -> dict:
        return self._friends_answer(lambda: self._friends.set_enabled(uuid, enabled is True))

    def friends_set_mode(self, uuid: str, mode: str) -> dict:
        return self._friends_answer(lambda: self._friends.set_mode(uuid, mode))

    def friends_set_share(self, uuid: str, share: bool) -> dict:
        return self._friends_answer(lambda: self._friends.set_share_server(uuid, share is True))

    def friends_add(self, uuid: str, code: str) -> dict:
        return self._friends_answer(lambda: self._friends.add(uuid, code))

    def friends_respond(self, uuid: str, friend_id: str, accept: bool) -> dict:
        return self._friends_answer(lambda: self._friends.respond(uuid, friend_id, accept is True))

    def friends_cancel(self, uuid: str, friend_id: str) -> dict:
        """Take back a request nobody answered yet."""
        return self._friends_answer(lambda: self._friends.remove(uuid, friend_id))

    def friends_remove(self, uuid: str, friend_id: str, name: str) -> dict:
        if not self._confirm("Remove friend", f"Remove {self._friends_name(name)} from your friends?\n\n"
                             "You also disappear from their list."):
            return {"ok": False, "cancelled": True}
        return self._friends_answer(lambda: self._friends.remove(uuid, friend_id))

    def friends_block(self, uuid: str, friend_id: str, name: str) -> dict:
        if not self._confirm("Block player", f"Block {self._friends_name(name)}?\n\nThey can't see you or send you "
                             "requests, and they aren't told. You can unblock them under Privacy."):
            return {"ok": False, "cancelled": True}
        return self._friends_answer(lambda: self._friends.block(uuid, friend_id))

    def friends_unblock(self, uuid: str, friend_id: str) -> dict:
        return self._friends_answer(lambda: self._friends.unblock(uuid, friend_id))

    def friends_new_code(self, uuid: str) -> dict:
        if not self._confirm("New friend code", "Get a new friend code?\n\nYour old code stops working. "
                             "You keep your friends."):
            return {"ok": False, "cancelled": True}
        return self._friends_answer(lambda: self._friends.replace_code(uuid))

    def friends_delete(self, uuid: str) -> dict:
        if not self._confirm("Delete friends data", "Delete your friends list, code and status for this account?\n\n"
                             "This can't be undone. Your Minecraft account, worlds and servers are not touched."):
            return {"ok": False, "cancelled": True}
        return self._friends_answer(lambda: self._friends.delete_identity(uuid))

    def friends_copy_code(self) -> dict:
        code = self._friends.state()["code"]
        if not code or not self._x_app().copy_text_to_clipboard(code):
            return {"ok": False, "error": "Couldn't copy the code. Select it and press Ctrl+C."}
        return {"ok": True}

    def friends_join_plan(self, uuid: str, friend_id: str, version: str, variant: str) -> dict:
        """How to join a friend with the version selected beside Play.

        Starts nothing. The page goes through play() with one of the options, so
        the pre-flight checks and the running-game guard apply as for any Join.
        """
        try:
            if self._game_running():
                raise FriendsError("Minecraft is already running. Close it, then join your friend.")
            friend = self._friends.friend(uuid, friend_id)
            activity = friend.activity
            if activity.kind != MULTIPLAYER or activity.host is None:
                raise FriendsError(f"{friend.name} isn't on a server you can join any more.")
            choices = self._friends_choices()
            selected = next((c for c in choices if (c["version"], c["variant"]) == (version, variant)), None)
            if selected is None and version and variant in ("vanilla", "fabric", "optimized"):
                # Selected beside Play but not installed yet; Play would install it.
                selected = {"version": version, "variant": variant, "loader": variant, "pack": "",
                            "label": f"{variant.capitalize()} {version}"}
            plan = match_version(activity, choices, selected)
        except FriendsError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- the page must never see a traceback
            LOG.warning("Planning a join failed (%s).", type(exc).__name__)
            return {"ok": False, "error": "Couldn't check your installed versions. Try again in a moment."}
        return {"ok": True, "name": friend.name, "join": {"host": activity.host, "port": activity.port}, **plan}

    # -- helpers -----------------------------------------------------------------

    @staticmethod
    def _friends_name(name: object) -> str:
        text = "".join(ch for ch in name if ch.isalnum() or ch == "_")[:16] if isinstance(name, str) else ""
        return text or "this player"

    def _friends_choices(self) -> list[dict[str, Any]]:
        """Everything installed, with the loader and pack a friend's is compared to."""
        listed = self.extra_version_choices()
        if not listed.get("ok"):
            raise FriendsError(listed.get("error") or "Couldn't read the installed versions.")
        packs = self._x_installed_packs(self._x_game_dir())
        choices = []
        for choice in listed["choices"]:
            variant, pack = choice["variant"], ""
            loader = choice.get("loader") or variant
            if variant.startswith(PACK_PREFIX):
                found = packs.get(variant[len(PACK_PREFIX):])
                loader, pack = "modpack", (found.project_id or "") if found else ""
            choices.append({"version": choice["version"], "variant": variant, "label": choice["label"],
                            "loader": loader, "pack": pack})
        return choices
