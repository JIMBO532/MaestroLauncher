"""Several saved Minecraft accounts, one of them active.

The store is ``<directory>/maestro_accounts.json``::

    {"format": 1, "active": "<uuid>|null",
     "accounts": [{"uuid", "username", "refresh_token_protected", "protection",
                   "added_at", "last_used", "needs_sign_in"}]}

Refresh tokens are encrypted with Windows DPAPI (current-user scope, with an
application entropy constant) and base64-encoded. Off Windows they are only
base64-encoded and the entry says ``"protection": "plain"``.

Every read-modify-write holds an in-process lock and a lock file beside the
store, and every write is atomic, so two refreshes cannot clobber each other.
The first access migrates the single-account ``maestro_account.json`` written by
older versions, without asking anyone to sign in again.

Nothing here ever puts a token into an exception message, a repr or a log.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from core import auth, disk
from core.auth import Account, AuthError, LoginRequired

STORE_FILENAME = "maestro_accounts.json"
STORE_FORMAT = 1
MIGRATED_SUFFIX = ".migrated"

# Mixed into DPAPI so another program running as the same user cannot decrypt
# our blobs just by calling CryptUnprotectData on them.
_DPAPI_ENTROPY = b"MaestroLauncher/accounts/v1"

_LOCK_TIMEOUT = 10.0
_STALE_LOCK_AGE = 30.0


class AccountStoreError(AuthError):
    """The saved-accounts file could not be read or written."""


class AccountNotFound(AccountStoreError):
    """No saved account has that uuid."""


class AccountNeedsSignIn(LoginRequired):
    """This saved account's login is dead; it stays listed until signed in again."""

    def __init__(self, message: str, uuid: str, username: str) -> None:
        super().__init__(message)
        self.uuid = uuid
        self.username = username


@dataclass(frozen=True)
class StoredAccount:
    """One saved account, as the GUI should see it. Carries no token."""

    uuid: str
    username: str
    added_at: str
    last_used: str
    needs_sign_in: bool
    is_active: bool
    protection: str  # "dpapi" or "plain"


# -- token protection ---------------------------------------------------------


def _dpapi_available() -> bool:
    return sys.platform == "win32"


if _dpapi_available():
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CRYPTPROTECT_UI_FORBIDDEN = 0x01

    for _fn in (_crypt32.CryptProtectData, _crypt32.CryptUnprotectData):
        _fn.argtypes = [
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,  # description in / out pointer
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        _fn.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(data: bytes) -> tuple["_DataBlob", object]:
        buffer = ctypes.create_string_buffer(data, len(data))
        blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        return blob, buffer  # keep the buffer alive alongside the blob

    def _dpapi(data: bytes, protect: bool) -> bytes:
        data_in, keep_in = _blob(data)
        entropy, keep_entropy = _blob(_DPAPI_ENTROPY)
        data_out = _DataBlob()
        fn = _crypt32.CryptProtectData if protect else _crypt32.CryptUnprotectData
        ok = fn(
            ctypes.byref(data_in), None, ctypes.byref(entropy), None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(data_out),
        )
        del keep_in, keep_entropy
        if not ok:
            raise OSError(ctypes.get_last_error(), "DPAPI call failed")
        try:
            return ctypes.string_at(data_out.pbData, data_out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))


def protect_token(token: str) -> tuple[str, str]:
    """Encrypt a refresh token for storage. Returns (base64 text, protection)."""
    raw = token.encode("utf-8")
    if _dpapi_available():
        try:
            return base64.b64encode(_dpapi(raw, protect=True)).decode("ascii"), "dpapi"
        except OSError as exc:
            raise AccountStoreError(
                "Windows would not encrypt the saved login. Try again; if it keeps "
                "happening, restart the PC."
            ) from exc
    return base64.b64encode(raw).decode("ascii"), "plain"


def unprotect_token(stored: str, protection: str) -> str:
    """Reverse ``protect_token``. Raises ValueError/OSError when it cannot."""
    raw = base64.b64decode(stored.encode("ascii"), validate=True)
    if protection == "dpapi":
        if not _dpapi_available():
            raise OSError("DPAPI is only available on Windows")
        raw = _dpapi(raw, protect=False)
    elif protection != "plain":
        raise ValueError("unknown protection")
    return raw.decode("utf-8")


# -- locking and file I/O -----------------------------------------------------

_registry_lock = threading.Lock()
_thread_locks: dict[str, threading.Lock] = {}


def _named_lock(key: str) -> threading.Lock:
    with _registry_lock:
        return _thread_locks.setdefault(key, threading.Lock())


def store_path(directory: Path | str) -> Path:
    """Where the saved-accounts file lives inside a given directory."""
    return Path(directory).expanduser() / STORE_FILENAME


def _key(directory: Path | str) -> str:
    return os.path.normcase(os.path.abspath(Path(directory).expanduser()))


@contextlib.contextmanager
def _store_lock(directory: Path | str) -> Iterator[None]:
    """Hold the in-process lock and the cross-process lock file."""
    path = store_path(directory)
    lock_path = path.with_name(path.name + ".lock")
    with _named_lock("store:" + _key(directory)):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AccountStoreError(
                f"Could not create the folder {path.parent} for saved accounts "
                f"({exc.strerror or type(exc).__name__})."
            ) from exc
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > _STALE_LOCK_AGE:
                        # Left behind by a crashed launcher.
                        lock_path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise AccountStoreError(
                        "Another copy of MaestroLauncher is busy with the saved "
                        "accounts. Close it and try again."
                    ) from None
                time.sleep(0.02)
                continue
            except PermissionError:
                # Windows reports a lock file that is mid-delete this way.
                if time.monotonic() > deadline:
                    raise AccountStoreError(
                        "Could not lock the saved accounts file. Try again."
                    ) from None
                time.sleep(0.02)
                continue
            except OSError as exc:
                raise AccountStoreError(
                    f"Could not lock the saved accounts file "
                    f"({exc.strerror or type(exc).__name__})."
                ) from exc
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            except OSError:
                pass  # A full drive. That the file is there is the lock; what is in it is only for people.
            finally:
                os.close(fd)
            break
        try:
            yield
        finally:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                # Goes stale and is cleared after _STALE_LOCK_AGE.
                pass


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _empty_store() -> dict:
    return {"format": STORE_FORMAT, "active": None, "accounts": []}


def _valid_store(data: object) -> bool:
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        return False
    if not isinstance(data.get("format"), int):
        return False
    for entry in data["accounts"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("uuid"), str) or not entry["uuid"]:
            return False
        if not isinstance(entry.get("refresh_token_protected", ""), str):
            return False
    active = data.get("active")
    return active is None or isinstance(active, str)


def _aside_name(path: Path, tag: str) -> Path:
    """A free name beside ``path`` to move it to; never overwrites anything."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.{tag}-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{tag}-{stamp}-{counter}")
        counter += 1
    return candidate


def _move_aside(path: Path, target: Path) -> None:
    try:
        os.replace(path, target)
    except OSError as exc:
        raise AccountStoreError(
            f"Could not move {path.name} out of the way "
            f"({exc.strerror or type(exc).__name__}). Close other programs using it and try again."
        ) from exc


def _read_locked(directory: Path | str) -> Optional[dict]:
    """Read the store. None if absent; a corrupt file is renamed aside first."""
    path = store_path(directory)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AccountStoreError(
            f"Could not read the saved accounts ({exc.strerror or type(exc).__name__})."
        ) from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        data = None
    if _valid_store(data):
        if data["format"] > STORE_FORMAT:
            raise AccountStoreError(
                "The saved accounts were written by a newer MaestroLauncher. "
                "Update the launcher to use them."
            )
        return data
    # Corrupt: keep it for inspection, never delete, and start afresh.
    _move_aside(path, _aside_name(path, "corrupt"))
    return None


def _write_locked(directory: Path | str, data: dict) -> None:
    path = store_path(directory)
    try:
        auth.atomic_write_bytes(path, json.dumps(data, indent=2).encode("utf-8"))
    except OSError as exc:
        raise AccountStoreError(
            f"Could not save the accounts to {path} ({exc.strerror or type(exc).__name__}). "
            "Check the folder is not read-only and the disk is not full."
        ) from exc


def _migrate_locked(directory: Path | str) -> tuple[dict, bool]:
    """Load the store, importing the old single-account file if needed."""
    old_path = auth.account_path(directory)
    data = _read_locked(directory)

    if data is not None:
        # A previous run may have written the store and then died before the
        # rename; finish that job, but only for a login the store already has.
        if old_path.exists():
            old = auth.load_account(directory)
            if old is not None and any(e["uuid"] == old.uuid for e in data["accounts"]):
                _move_aside(old_path, _migrated_name(old_path))
        return data, False

    if not old_path.exists():
        return _empty_store(), False

    old = auth.load_account(directory)
    if old is None or not old.uuid:
        # Unreadable or empty old file: nothing to import, and leave it be.
        return _empty_store(), False

    data = _empty_store()
    protected, protection = protect_token(old.refresh_token)
    now = _now()
    data["accounts"].append({
        "uuid": old.uuid,
        "username": old.username,
        "refresh_token_protected": protected,
        "protection": protection,
        "added_at": now,
        "last_used": now,
        "needs_sign_in": False,
    })
    data["active"] = old.uuid
    _write_locked(directory, data)  # the old file stays until this succeeded
    _move_aside(old_path, _migrated_name(old_path))
    return data, True


def _migrated_name(old_path: Path) -> Path:
    target = old_path.with_name(old_path.name + MIGRATED_SUFFIX)
    return target if not target.exists() else _aside_name(target, "dup")


@contextlib.contextmanager
def _transaction(directory: Path | str) -> Iterator[dict]:
    """Lock, load (migrating if needed), let the caller mutate, write back."""
    with _store_lock(directory):
        data, _ = _migrate_locked(directory)
        before = json.dumps(data, sort_keys=True)
        yield data
        # Only on a clean exit: a half-applied change is never written.
        if json.dumps(data, sort_keys=True) != before:
            _write_locked(directory, data)


def _find(data: dict, uuid: str) -> Optional[dict]:
    for entry in data["accounts"]:
        if entry["uuid"] == uuid:
            return entry
    return None


def _to_stored(entry: dict, active: Optional[str]) -> StoredAccount:
    return StoredAccount(
        uuid=entry["uuid"],
        username=str(entry.get("username", "")),
        added_at=str(entry.get("added_at", "")),
        last_used=str(entry.get("last_used", "")),
        needs_sign_in=bool(entry.get("needs_sign_in", False)),
        is_active=entry["uuid"] == active,
        protection=str(entry.get("protection", "plain")),
    )


# -- public API ---------------------------------------------------------------


def migrate(directory: Path | str) -> bool:
    """Import the old ``maestro_account.json`` once. True if it imported one.

    Safe to call every start; every other function here calls it implicitly.
    The old file is renamed to ``maestro_account.json.migrated``, never deleted,
    and only after the new store was written.
    """
    with _store_lock(directory):
        _, migrated = _migrate_locked(directory)
        return migrated


def list_accounts(directory: Path | str) -> list[StoredAccount]:
    """Every saved account, most recently used first."""
    with _transaction(directory) as data:
        entries = sorted(data["accounts"], key=lambda e: str(e.get("last_used", "")), reverse=True)
        return [_to_stored(e, data.get("active")) for e in entries]


def get_active(directory: Path | str) -> Optional[StoredAccount]:
    """The active account, or None when nobody is signed in."""
    with _transaction(directory) as data:
        active = data.get("active")
        entry = _find(data, active) if active else None
        return _to_stored(entry, active) if entry else None


def set_active(directory: Path | str, uuid: str) -> StoredAccount:
    """Make a saved account the active one."""
    with _transaction(directory) as data:
        entry = _find(data, uuid)
        if entry is None:
            raise AccountNotFound("That account is no longer saved. Add it again.")
        data["active"] = uuid
        entry["last_used"] = _now()
        return _to_stored(entry, uuid)


def add_or_update(directory: Path | str, account: Account, make_active: bool = True) -> StoredAccount:
    """Save a freshly signed-in account.

    The same uuid replaces that account's token (and clears its needs-sign-in
    flag); a new uuid is appended. Either way it becomes active by default.
    """
    if not account.uuid or not account.refresh_token:
        raise AccountStoreError("That sign in did not return a login that can be saved. Sign in again.")
    protected, protection = protect_token(account.refresh_token)
    with _transaction(directory) as data:
        now = _now()
        entry = _find(data, account.uuid)
        if entry is None:
            entry = {"uuid": account.uuid, "added_at": now}
            data["accounts"].append(entry)
        entry.update({
            "username": account.username,
            "refresh_token_protected": protected,
            "protection": protection,
            "last_used": now,
            "needs_sign_in": False,
        })
        if make_active or not data.get("active"):
            data["active"] = account.uuid
        return _to_stored(entry, data["active"])


def remove(directory: Path | str, uuid: str) -> Optional[StoredAccount]:
    """Forget an account and its stored token. Returns the new active account.

    If the removed one was active, the most recently used remaining account
    becomes active (or none). Removing an unknown uuid changes nothing.
    """
    _forget_archived(directory, uuid)  # First: when that fails nothing has changed, and it can be tried again.
    with _transaction(directory) as data:
        data["accounts"] = [e for e in data["accounts"] if e["uuid"] != uuid]
        active = data.get("active")
        if active == uuid or (active and _find(data, active) is None):
            remaining = sorted(
                data["accounts"], key=lambda e: str(e.get("last_used", "")), reverse=True
            )
            data["active"] = remaining[0]["uuid"] if remaining else None
        active = data.get("active")
        entry = _find(data, active) if active else None
        return _to_stored(entry, active) if entry else None


def _forget_archived(directory: Path | str, uuid: str) -> None:
    """Delete the copies of the old single-account file that hold this account's login."""
    old_path = auth.account_path(directory)
    for path in old_path.parent.glob(old_path.name + "*"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("uuid") == uuid:
                path.unlink()
        except (ValueError, FileNotFoundError):
            continue
        except OSError as exc:
            raise AccountStoreError(
                f"An old copy of its login could not be deleted. {disk.explain(exc)} "
                f"Delete {path} yourself, then try again."
            ) from exc


def load_token(directory: Path | str, uuid: str) -> str:
    """The decrypted refresh token for one account.

    Raises AccountNotFound, or AccountNeedsSignIn (and flags the account) when
    the token cannot be decrypted -- e.g. the folder was copied from another PC
    or Windows user, which DPAPI rightly refuses.
    """
    with _transaction(directory) as data:
        entry = _find(data, uuid)
        if entry is None:
            raise AccountNotFound("That account is no longer saved. Add it again.")
        username = str(entry.get("username", ""))
        stored = entry.get("refresh_token_protected", "")
        try:
            if not stored:
                raise ValueError("empty")
            return unprotect_token(stored, str(entry.get("protection", "plain")))
        except (ValueError, OSError, binascii.Error, UnicodeDecodeError):
            # Flag it (written when the transaction closes), raise after.
            entry["needs_sign_in"] = True
    raise AccountNeedsSignIn(
        f"The saved login for {username or 'this account'} can't be used on this "
        "PC or Windows user. Sign in again.",
        uuid,
        username,
    )


def save_rotated_token(directory: Path | str, uuid: str, refresh_token: str) -> None:
    """Store a renewed refresh token for exactly this account."""
    if not refresh_token:
        raise AccountStoreError("Renewing the login returned no token to save. Sign in again.")
    protected, protection = protect_token(refresh_token)
    with _transaction(directory) as data:
        entry = _find(data, uuid)
        if entry is None:
            # Removed while the refresh was in flight: do not resurrect it.
            raise AccountNotFound("That account was removed while its login was being renewed.")
        entry["refresh_token_protected"] = protected
        entry["protection"] = protection
        entry["needs_sign_in"] = False
        entry["last_used"] = _now()


def _set_needs_sign_in(directory: Path | str, uuid: str, refused: str) -> bool:
    """Flag the account, unless a newer login than the ``refused`` one was saved meanwhile."""
    with _transaction(directory) as data:
        entry = _find(data, uuid)
        if entry is None:
            return True
        try:
            current = unprotect_token(entry.get("refresh_token_protected", ""), str(entry.get("protection", "plain")))
        except (ValueError, OSError):
            current = refused
        if current == refused:
            entry["needs_sign_in"] = True
        return current == refused


def ensure_fresh(client_id: str, directory: Path | str, uuid: str) -> Account:
    """Renew one account's login and return it with a usable access token.

    Only this account's token is read and rewritten. Concurrent calls for the
    same account are serialised so the rotated token is never lost.

    * Dead login -> the account is flagged ``needs_sign_in`` (kept in the
      list) and ``AccountNeedsSignIn`` is raised.
    * Offline -> ``auth.AuthOffline`` is raised and nothing is changed.
    """
    with _named_lock(f"refresh:{_key(directory)}:{uuid}"):
        token = load_token(directory, uuid)
        username = next((a.username for a in list_accounts(directory) if a.uuid == uuid), "")
        try:
            account = auth.refresh(client_id, token)
        except LoginRequired as exc:
            if not _set_needs_sign_in(directory, uuid, token):
                raise AuthError("This account was just signed in again. Try once more.") from exc
            raise AccountNeedsSignIn(
                f"The saved login for {username or 'this account'} has expired. Sign in again.",
                uuid,
                username,
            ) from exc
        if account.uuid != uuid:
            # Never let one account's token land in another's slot.
            raise AccountStoreError(
                "Microsoft returned a different Minecraft account than the one saved. "
                "Remove it and add it again."
            )
        save_rotated_token(directory, uuid, account.refresh_token)
        if account.username and account.username != username:
            with _transaction(directory) as data:
                entry = _find(data, uuid)
                if entry is not None:
                    entry["username"] = account.username
        return account


def refresh_active(client_id: str, directory: Path | str) -> Account:
    """``ensure_fresh`` for the active account. LoginRequired if there is none."""
    active = get_active(directory)
    if active is None:
        raise LoginRequired("No account is signed in. Click Sign in.")
    return ensure_fresh(client_id, directory, active.uuid)


def sign_in(
    client_id: str,
    directory: Path | str,
    select_account: bool = True,
    redirect_uri: str = auth.DEFAULT_REDIRECT_URI,
    timeout: float = auth.DEFAULT_TIMEOUT,
    open_browser: bool = True,
    on_status: Optional[auth.StatusCallback] = None,
) -> Account:
    """Interactive Microsoft sign in, saved into the store as the active account.

    ``select_account=True`` (the default here) shows Microsoft's account picker,
    which "Add account" needs.
    """
    account = auth.login(
        client_id,
        redirect_uri=redirect_uri,
        timeout=timeout,
        open_browser=open_browser,
        on_status=on_status,
        select_account=select_account,
    )
    add_or_update(directory, account, make_active=True)
    return account
