"""Microsoft accounts: restoring the saved login, signing in, switching and removing."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

from core import accounts, skins
from core.accounts import AccountNeedsSignIn
from core.auth import Account, AuthError, LoginCancelled

LOG = logging.getLogger("maestro")


class AccountsApi:
    """Mixed into app.Api."""

    # -- accounts --------------------------------------------------------------
    #
    # Several Microsoft accounts, one active, stored by core.accounts beside
    # the game folder (it migrates the old single maestro_account.json the
    # first time it is read). self._account is the active one's live session:
    # its access token, or an empty one while offline. Tokens never reach the
    # page -- it gets uuids, names, flags and cached skin images only.

    def _accounts_payload(self, directory: Path) -> list[dict]:
        try:
            stored = accounts.list_accounts(directory)
        except AuthError:
            LOG.exception("Could not read the saved accounts in %s", directory)
            return []
        payload = []
        for entry in stored:
            try:
                head = skins.load_cached_skin(self._x_app().skins_cache_dir(), entry.uuid)
            except skins.SkinError:
                head = None
            payload.append(
                {
                    "uuid": entry.uuid,
                    "username": entry.username or "Player",
                    "active": entry.is_active,
                    "needsSignIn": entry.needs_sign_in,
                    "skin": self._x_app()._png_data_url(head),
                }
            )
        return payload

    def _push_accounts(self, directory: Path) -> None:
        self._push("account", "onAccounts", {"accounts": self._accounts_payload(directory)})

    def get_accounts(self) -> dict:
        """The saved accounts, for the account panel. No tokens."""
        return {"ok": True, "accounts": self._accounts_payload(self._directory)}

    def _set_account(self, account: Optional[Account]) -> None:
        """Replace the live session under _folder_lock. Previews belong to one identity."""
        if account is None or self._account is None or account.uuid != self._account.uuid:
            self._pending_skin = None
        self._account = account
        self._friends.set_account(account.uuid if account else None, account.username if account else "")
        self._account_obtained = time.monotonic() if account and account.access_token else None
        if account and account.access_token and account.access_token != self._x_app().OFFLINE_ACCESS_TOKEN:
            self._session_tokens.add(account.access_token)

    def restore_account(self) -> dict:
        """Bring back the active saved account on startup, without a browser.

        ``accounts.ensure_fresh`` renews the saved token and never falls
        through to an interactive login, so a dead one just leaves the panel
        saying "Sign in again" rather than opening a browser nobody asked for.
        """
        with self._busy_lock:
            if self._restoring:
                return {"ok": True}
            if self._busy:
                return {"ok": False, "error": "Wait for the current job to finish, then try again."}
            directory, generation = self._folder_snapshot()
            self._restoring = True
            result = self._spawn("maestro-restore", self._restore_account_worker, directory, generation)
            if not result["ok"]:
                self._restoring = False
        return result

    def _restore_account_worker(self, directory: Path, generation: int) -> None:
        try:
            self._restore_account(directory, generation)
        except Exception:  # noqa: BLE001 -- a restore must never leave Sign in blocked
            LOG.exception("Restoring the saved login failed unexpectedly")
            self._while_current(generation, lambda: self._push("account", "onSignedOut", {"message": None}))
        finally:
            with self._busy_lock:
                if self._folder_generation == generation:
                    self._restoring = False

    def _restore_account(self, directory: Path, generation: int) -> None:
        # The saved accounts live inside the game folder, alongside versions
        # and mods, so a login restored for a folder that is no longer the
        # current one is dropped rather than signing the new folder in.
        def push(event: str, payload: dict) -> bool:
            def send() -> None:
                if event == "onSignedOut":
                    self._set_account(None)
                self._push("account", event, payload)

            return self._while_current(generation, send)

        try:
            active = accounts.get_active(directory)
        except AuthError as exc:
            push(
                "onSignedOut",
                {"message": f"Could not read your saved accounts: {exc} Click Sign in to add your account again."},
            )
            return
        self._while_current(generation, lambda: self._push_accounts(directory))
        if active is None:
            push("onSignedOut", {"message": None})
            return
        if active.needs_sign_in:
            push(
                "onSignedOut",
                {
                    "username": active.username,
                    "message": (
                        f"The saved login for {active.username} has expired. Click Sign in at "
                        "the top right, then Sign in again next to your name."
                    ),
                },
            )
            return

        client_id = self._x_app()._client_id()
        if client_id is None:
            push(
                "onSignedOut",
                {
                    "username": active.username,
                    "message": (
                        f"Signed in as {active.username} last time, but there is no Azure "
                        "client ID to renew it with. See PLAN.md M0."
                    ),
                },
            )
            return

        if not push("onRestoring", {"username": active.username}):
            return
        try:
            account = accounts.ensure_fresh(client_id, directory, active.uuid)
        except AccountNeedsSignIn as exc:
            # The normal end of a token's life, not an error worth shouting
            # about. The account stays listed, marked "Sign in again".
            push(
                "onSignedOut",
                {
                    "username": exc.username or active.username,
                    "message": f"{exc} Click Sign in at the top right, then Sign in again next to your name.",
                },
            )
            self._while_current(generation, lambda: self._push_accounts(directory))
            return
        except AuthError as exc:
            if self._x_app()._is_network_failure(exc):
                # Offline. Keep the account so single-player still works;
                # Play tries to renew it again, and goes online if it can.
                def offline() -> None:
                    self._set_account(Account(
                        username=active.username or "Player",
                        uuid=active.uuid,
                        access_token="",
                        refresh_token="",
                    ))
                    self._push(
                        "account",
                        "onSignedIn",
                        {"username": active.username or "Player", "uuid": active.uuid, "offline": True},
                    )
                    self._notice(
                        "Could not reach Microsoft to check your login, so you are signed in "
                        "offline: single-player works, multiplayer needs the internet."
                    )

                if not self._while_current(generation, offline):
                    LOG.info("Dropping the offline login for %s: the game folder changed.", directory)
                return
            push(
                "onSignedOut",
                {
                    "username": active.username,
                    "message": f"Could not restore your login: {exc} Click Sign in to try again.",
                },
            )
            return

        def signed_in() -> None:
            self._set_account(account)
            self._push("account", "onSignedIn", {"username": account.username, "uuid": account.uuid})
            self._push_accounts(directory)

        if not self._while_current(generation, signed_in):
            LOG.info("Dropping the login restored for %s: the game folder changed.", directory)

    def sign_in(self) -> dict:
        """Add an account (or sign one in again): Microsoft's account picker
        in the browser, off the UI thread. The new login becomes active."""
        client_id = self._x_app()._client_id()
        if client_id is None:
            return {
                "ok": False,
                "error": (
                    "No Azure client ID. Put MAESTRO_CLIENT_ID=<the id> in a .env file "
                    "beside the launcher. See PLAN.md M0."
                ),
            }
        if self._restoring:
            # Renewing the same refresh token twice at once can burn it, and
            # the restore is about to sign them in anyway.
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        if not self._claim():
            return {"ok": False, "error": "Something else is still running."}
        if self._restoring:
            self._release()
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        return self._start_job("maestro-login", self._sign_in_worker, client_id)

    def _sign_in_worker(self, client_id: str) -> None:
        directory = self._directory
        self._status("Opening your browser to sign in with Microsoft...")
        try:
            # select_account so "Add account" can pick a different Microsoft
            # account rather than silently reusing the one already signed in.
            account = accounts.sign_in(
                client_id, directory, select_account=True, on_status=self._status
            )
        except LoginCancelled:
            # Whoever was signed in before stays signed in.
            self._failed("Sign in was cancelled.")
            self._push_accounts(directory)
            return
        except Exception as exc:  # noqa: BLE001 -- AuthError, or anything that would keep the lock
            if not isinstance(exc, AuthError):
                LOG.exception("Sign in failed unexpectedly")
            self._failed(f"Sign in failed: {exc} Click Sign in to try again.")
            self._push_accounts(directory)
            return

        with self._folder_lock:
            self._set_account(account)
        self._push("account", "onSignedIn", {"username": account.username, "uuid": account.uuid})
        self._push_accounts(directory)
        self._result(f"Signed in as {account.username}.")

    def switch_account(self, uuid: str) -> dict:
        """Make another saved account the active one and renew its login."""
        if not isinstance(uuid, str) or not uuid:
            return {"ok": False, "error": "No account given."}
        if self._restoring:
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        # Held through the switch, like set_game_folder(): a Play claiming the
        # flag between a bare check and the switch would start with one
        # account and have it swapped (or emptied) under its worker.
        with self._busy_lock:
            if self._busy or self._restoring:
                return {"ok": False, "error": "Wait for the current job to finish, then switch accounts."}
            directory = self._directory
            try:
                chosen = accounts.set_active(directory, uuid)
            except AuthError as exc:
                self._push_accounts(directory)
                return {"ok": False, "error": str(exc)}
            with self._folder_lock:
                self._set_account(None)
            LOG.info("Switched the active account to %s", chosen.username)
            return self.restore_account()

    def remove_account(self, uuid: str) -> dict:
        """Forget a saved account, after asking. A running game is left alone.

        If it was the active one, the most recently used account left takes
        over; with none left the panel goes back to "Sign in".
        """
        if not isinstance(uuid, str) or not uuid:
            return {"ok": False, "error": "No account given."}
        if self._restoring:
            # A restore still in flight for the account being removed would
            # sign it back in after the removal (and race the takeover's own
            # restore below).
            return {"ok": False, "error": "Still checking your saved login -- give it a moment."}
        with self._busy_lock:
            if self._busy:
                return {"ok": False, "error": "Wait for the current job to finish, then remove the account."}
        directory, generation = self._folder_snapshot()
        try:
            known = {entry.uuid: entry for entry in accounts.list_accounts(directory)}
        except AuthError as exc:
            return {"ok": False, "error": str(exc)}
        entry = known.get(uuid)
        if entry is None:
            self._push_accounts(directory)
            return {"ok": False, "error": "That account is no longer saved."}
        if not self._confirm(
            "Remove account",
            f"Remove {entry.username or 'this account'} from MaestroLauncher?\n\n"
            "Its saved login is deleted from this PC. Your worlds, mods and the "
            "Minecraft account itself are not touched, and you can add it again "
            "any time with Add account.",
            needed=True,
        ):
            return {"ok": False, "cancelled": True}
        # Asked again under the flag: a Play (or a restore) may have started
        # while the box was open, and its worker holds the account.
        with self._busy_lock:
            if generation != self._folder_generation:
                return {"ok": False, "error": "The game folder changed. Reopen Accounts and try again."}
            if self._busy or self._restoring:
                return {"ok": False, "error": "Wait for the current job to finish, then remove the account."}
            try:
                new_active = accounts.remove(directory, uuid)
            except AuthError as exc:
                return {"ok": False, "error": f"Could not remove the account: {exc}"}
            was_active = self._account.uuid == uuid if self._account is not None else entry.is_active
            if was_active:
                with self._folder_lock:
                    self._set_account(None)
                if new_active is not None:
                    self._result(f"Removed {entry.username}. Switching to {new_active.username}...")
                    return self.restore_account()

        if was_active:
            self._push("account", "onSignedOut", {"message": None})
        self._push_accounts(directory)
        self._result(f"Removed {entry.username}.")
        return {"ok": True}
