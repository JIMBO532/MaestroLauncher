"""Microsoft account login for MaestroLauncher.

Wraps ``minecraft_launcher_lib.microsoft_account``: builds a PKCE login URL,
catches the OAuth redirect on a short-lived local HTTP server, exchanges the code
for a Minecraft token, and keeps the refresh token on disk so a restart does not
mean logging in again.

Nothing here imports a GUI or a browser widget -- ``login()`` shells out to the
system browser and waits for the redirect, so the whole flow is drivable from a
terminal or from a worker thread behind the GUI.

**This needs an approved Azure app** (PLAN.md M0). Until the Minecraft API
permission request is granted, ``api.minecraftservices.com`` answers 403 and the
final step of the login fails; that arrives here as ``AzureAppNotApproved`` with
an explanation rather than a library traceback.

Tokens are secrets. ``Account`` keeps them out of its repr, they are never put in
an exception message, and the saved file is written owner-only where the OS
supports it.
"""

from __future__ import annotations

import codecs
import html
import json
import logging
import os
import tempfile
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Optional

import minecraft_launcher_lib as mll
import requests

from core import disk, net

# Must match the redirect URI registered on the Azure app exactly, including the
# path and the lack of a trailing slash.
DEFAULT_REDIRECT_URI = "http://localhost:8000/callback"

# The file the refresh token lives in, inside whichever directory the caller picks.
ACCOUNT_FILENAME = "maestro_account.json"

# How long to wait for the person to finish logging in before giving up.
DEFAULT_TIMEOUT = 300.0

StatusCallback = Callable[[str], None]

# The launcher puts its language here; the page in the browser is the one thing core says by itself.
translate: Callable[[str], str] = str

_BROWSER_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>MaestroLauncher</title></head>
<body style="font-family:system-ui;text-align:center;padding-top:4rem">
<h2>{heading}</h2><p>{detail}</p><p>{close}</p>
</body></html>"""


class AuthError(RuntimeError):
    """Anything that stopped a login from finishing."""


class AzureAppNotApproved(AuthError):
    """The Azure app is not permitted to use the Minecraft API (PLAN.md M0)."""


class LoginRequired(AuthError):
    """No usable saved login. The caller must run an interactive ``login()``."""


class LoginCancelled(AuthError):
    """The person closed the browser or refused the consent screen."""


class AuthOffline(AuthError):
    """The login servers could not be reached. The saved login is still good."""


_OFFLINE_MESSAGE = (
    "You're offline, or Microsoft's login servers can't be reached right now. {reason} "
    "Your saved login has been kept."
)

_SERVICE_HICCUP_MESSAGE = (
    "Microsoft's sign-in service gave an unexpected answer. Try again in a few "
    "minutes. If it keeps happening, sign out and sign in again."
)


def _network_error(exc: requests.RequestException, what: str) -> AuthError:
    """Turn a requests failure into a plain-English AuthError.

    Connection failures and timeouts mean "offline", and so does a page that is
    not an answer at all (a hotel's sign-in page): callers must not treat them as
    a dead login. Anything else is the server misbehaving.
    """
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, requests.exceptions.JSONDecodeError)):
        return AuthOffline(_OFFLINE_MESSAGE.format(reason=net.explain(exc)))
    return AuthError(
        f"Could not reach the login servers while {what} ({type(exc).__name__}). "
        "Try again in a few minutes."
    )


@dataclass(frozen=True)
class Account:
    """A logged-in Minecraft account.

    ``access_token`` and ``refresh_token`` are deliberately kept out of the repr
    so they cannot leak into a log line or a traceback.
    """

    username: str
    uuid: str
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


def _to_account(data: dict) -> Account:
    """Turn the library's CompleteLoginResponse into our own type."""
    try:
        return Account(
            username=data["name"],
            uuid=data["id"],
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token", ""),
        )
    except KeyError as exc:
        raise AuthError(f"Microsoft returned a login response with no {exc} field.") from exc


class _Listener(HTTPServer):
    # On Windows, "reuse" means sharing a port another program listens on, and that one may get the login.
    allow_reuse_address = False


def _wait_for_redirect(
    redirect_uri: str,
    timeout: float,
    on_status: Optional[StatusCallback] = None,
    state: Optional[str] = None,
    ready: Optional[Callable[[], None]] = None,
) -> str:
    """Serve the redirect URI until the browser comes back, and return the URL hit.

    ``ready`` is called once it listens: before that there is no use in opening the browser.

    Runs a single-threaded HTTP server that answers exactly one real callback.
    Anything else (a favicon request, a stray probe) gets a 404 and is ignored.
    """
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "localhost"
    port = parsed.port or 80
    callback_path = parsed.path or "/"

    captured: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        # A connection that opens and then sends nothing (a browser preconnect)
        # would otherwise block handle_request() forever and the deadline below
        # would never be checked. The handler drops it after 5 s instead.
        timeout = 5

        # BaseHTTPRequestHandler logs every hit to stderr; core does not print.
        def log_message(self, format: str, *args: object) -> None:
            return

        def _reply(self, code: int, heading: str, detail: str) -> None:
            body = _BROWSER_PAGE.format(
                heading=html.escape(translate(heading)),
                detail=html.escape(translate(detail)),
                close=translate("You can close this tab and go back to MaestroLauncher."),
            ).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 -- name fixed by the stdlib
            if urllib.parse.urlparse(self.path).path != callback_path:
                self.send_response(404)
                self.end_headers()
                return

            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "error" in query:
                captured["error"] = query["error"][0]
                captured["error_description"] = query.get("error_description", [""])[0]
                self._reply(400, "Login failed", captured["error_description"] or captured["error"])
                return

            captured["url"] = f"{redirect_uri.split('?')[0]}?{urllib.parse.urlparse(self.path).query}"
            if state is not None and query.get("state") != [state]:  # login() refuses it.
                self._reply(400, "Login failed", "This page belongs to an earlier sign in. Start the login again.")
                return
            self._reply(200, "Signed in", "MaestroLauncher has what it needs.")

    try:
        server = _Listener((host, port), Handler)
    except OSError as exc:
        raise AuthError(
            f"Cannot listen on {host}:{port} for the login redirect: {exc}. "
            "Another program may already be using that port."
        ) from exc

    if on_status:
        on_status(f"Waiting for the browser to come back to {redirect_uri}")

    # A per-request timeout lets handle_request() return so the deadline is checked
    # even when nothing ever hits the port. The deadline is wall-clock: counting
    # handle_request() calls instead let a burst of stray requests (favicon
    # probes) end the wait early, and a slow request stretch it.
    server.timeout = 1.0
    deadline = time.monotonic() + timeout

    try:
        if ready:
            ready()
        while not captured:
            if time.monotonic() >= deadline:
                raise AuthError(
                    f"Timed out after {timeout:.0f}s waiting for the login redirect. "
                    "Click Sign in to try again."
                )
            server.handle_request()
    except KeyboardInterrupt:
        raise LoginCancelled("Login cancelled.") from None
    finally:
        server.server_close()

    if "error" in captured:
        detail = captured.get("error_description") or captured["error"]
        if captured["error"] in {"access_denied", "consent_required"}:
            raise LoginCancelled(f"Login was declined: {detail}")
        raise AuthError(f"Microsoft rejected the login: {detail}")

    return captured["url"]


def login(
    client_id: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    timeout: float = DEFAULT_TIMEOUT,
    open_browser: bool = True,
    on_status: Optional[StatusCallback] = None,
    select_account: bool = False,
) -> Account:
    """Run the interactive login and return the signed-in account.

    Opens the system browser, waits for the redirect on ``redirect_uri``, then
    exchanges the code. ``open_browser=False`` leaves opening it to the caller,
    which is what the GUI wants when it shows the URL itself.

    ``select_account=True`` makes Microsoft show its account picker instead of
    silently reusing whoever is signed in to the browser -- what "Add account"
    needs so a second Microsoft account can be chosen.
    """
    if not client_id:
        raise AuthError("No Azure client ID. See PLAN.md M0.")

    try:
        login_url, state, code_verifier = mll.microsoft_account.get_secure_login_data(
            client_id, redirect_uri
        )
    except Exception as exc:
        raise AuthError(f"Could not build the login URL: {exc}") from exc

    if select_account:
        login_url = _with_query_param(login_url, "prompt", "select_account")

    def go() -> None:
        if on_status:
            on_status("Opening your browser to sign in with Microsoft")
        if open_browser and not webbrowser.open(login_url):
            raise AuthError(f"Could not open a browser. Open this URL by hand:\n{login_url}")

    redirect_url = _wait_for_redirect(redirect_uri, timeout, on_status=on_status, state=state, ready=go)

    try:
        auth_code = mll.microsoft_account.parse_auth_code_url(redirect_url, state)
    except AssertionError:
        # The state we generated did not come back -- treat it as hostile.
        raise AuthError(
            "The login redirect carried the wrong state value and was rejected. "
            "Start the login again."
        ) from None
    except KeyError as exc:
        raise AuthError(f"The login redirect was missing its {exc} value.") from exc

    if on_status:
        on_status("Exchanging the code with Xbox Live and Minecraft services")

    return _exchange_code(client_id, redirect_uri, auth_code, code_verifier)


def _with_query_param(url: str, key: str, value: str) -> str:
    """Return ``url`` with ``key`` set to ``value``, replacing any existing one."""
    parts = urllib.parse.urlsplit(url)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k != key
    ]
    query.append((key, value))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _exchange_code(
    client_id: str,
    redirect_uri: str,
    auth_code: str,
    code_verifier: str,
) -> Account:
    """Trade the authorization code for a Minecraft session.

    Split out from ``login()`` so the failure mapping can be exercised without
    driving a browser.
    """
    try:
        data = mll.microsoft_account.complete_login(
            client_id, None, redirect_uri, auth_code, code_verifier
        )
    except mll.exceptions.AzureAppNotPermitted as exc:
        raise AzureAppNotApproved(
            "This Azure app is not approved for the Minecraft API, so Minecraft "
            "returned 403. Submit the Minecraft API permission request for the app "
            "and wait for approval (PLAN.md M0)."
        ) from exc
    except mll.exceptions.AccountNotOwnMinecraft as exc:
        raise AuthError(
            "That Microsoft account does not own Minecraft: Java Edition."
        ) from exc
    except requests.RequestException as exc:
        raise _network_error(exc, "finishing the sign in") from exc
    except KeyError as exc:
        if exc.args == ("Token",):  # The sign in itself worked; the next stop is Xbox.
            raise AuthError(
                "Xbox did not accept this account. Sign in once at xbox.com with it, and for a child's account "
                "ask a parent to allow it, then try again."
            ) from exc
        # Microsoft answered, but not with a token. complete_login() indexes the
        # token response straight away, so a refusal arrives as a bare
        # KeyError('access_token') and the real AADSTS code is thrown away.
        #
        # The Minecraft hop is not what failed here: complete_login() checks that
        # one itself and raises AzureAppNotPermitted, which is caught above. So a
        # KeyError means Microsoft's own token endpoint said no, and by far the
        # most common reason is the Azure app being registered with a "Web"
        # redirect URI. That makes it a confidential client, which Azure insists
        # must send a client secret (AADSTS70002) -- but this is a PKCE public
        # client and has no secret to send.
        raise AuthError(
            f"Microsoft refused the login and returned no {exc}. The usual cause is "
            "the redirect URI being registered under the wrong platform: it must be "
            'under "Mobile and desktop applications", not "Web". A Web redirect URI '
            "makes Azure demand a client secret that this PKCE login does not use. "
            f"Also check the client ID, and that the URI is exactly {redirect_uri}."
        ) from exc
    except Exception as exc:
        # Belt and braces: the GUI must never see a library traceback.
        raise AuthError(f"The login failed unexpectedly: {exc}") from exc

    return _to_account(data)


def _asked_again(client_id: str, refresh_token: str) -> Optional[str]:
    """Why Microsoft refused a login: the library drops the reason, so ask once more.

    Returns the new token when it works this time, None when the login is dead.
    Trouble of Microsoft's own, or on the way there, is raised.
    """
    try:
        answer = mll.microsoft_account.refresh_authorization_token(client_id, None, None, refresh_token)
    except requests.RequestException as exc:
        raise _network_error(exc, "renewing the saved login") from exc
    except ValueError as exc:
        raise AuthError(_SERVICE_HICCUP_MESSAGE) from exc
    answer = answer if isinstance(answer, dict) else {}
    if answer.get("error") in ("temporarily_unavailable", "server_error"):
        raise AuthError(_SERVICE_HICCUP_MESSAGE)
    if "error" in answer:
        return None
    if not answer.get("refresh_token"):
        raise AuthError(_SERVICE_HICCUP_MESSAGE)
    return answer["refresh_token"]


def refresh(client_id: str, refresh_token: str, *, again: bool = True) -> Account:
    """Trade a saved refresh token for a fresh session, without a browser.

    Raises ``LoginRequired`` when the token has expired or been revoked, which is
    the caller's cue to run ``login()`` again. Raises ``AuthOffline`` when the
    servers cannot be reached -- that must NOT be treated as a dead login.
    """
    if not client_id:
        raise AuthError("No Azure client ID. See PLAN.md M0.")
    if not refresh_token:
        raise LoginRequired("No saved refresh token.")

    try:
        data = mll.microsoft_account.complete_refresh(client_id, None, None, refresh_token)
    except mll.exceptions.InvalidRefreshToken as exc:
        if not again:
            raise AuthError(_SERVICE_HICCUP_MESSAGE) from exc
        if renewed := _asked_again(client_id, refresh_token):
            return refresh(client_id, renewed, again=False)
        # Microsoft does not say why it refused, so a wrong client ID looks the
        # same as a genuinely expired token. Either way the fix is a fresh login,
        # which then reports the real problem.
        raise LoginRequired(
            "The saved login could not be renewed. Sign in again."
        ) from exc
    except mll.exceptions.AzureAppNotPermitted as exc:
        raise AzureAppNotApproved(
            "This Azure app is not approved for the Minecraft API (PLAN.md M0)."
        ) from exc
    except mll.exceptions.AccountNotOwnMinecraft as exc:
        raise AuthError("That Microsoft account does not own Minecraft: Java Edition.") from exc
    except requests.RequestException as exc:
        # Includes requests' JSONDecodeError (an HTML error page from a proxy or
        # captive portal). ConnectionError/Timeout become AuthOffline.
        raise _network_error(exc, "renewing the saved login") from exc
    except KeyError as exc:
        # A refused refresh token is caught above: complete_refresh() checks the
        # token response for "error" first. A KeyError comes from a later hop
        # (Xbox Live, XSTS, Minecraft) answering without the expected field,
        # which is a service hiccup, not proof the saved login is dead. Mapping
        # it to LoginRequired used to make login_or_refresh() delete a good login.
        raise AuthError(_SERVICE_HICCUP_MESSAGE) from exc
    except Exception as exc:
        raise AuthError(
            f"Renewing the saved login failed unexpectedly ({type(exc).__name__}). "
            "Try again in a few minutes."
        ) from exc

    return _to_account(data)


def account_path(directory: Path | str) -> Path:
    """Where the saved account lives inside a given directory."""
    return Path(directory).expanduser() / ACCOUNT_FILENAME


def save_account(account: Account, directory: Path | str) -> Path:
    """Persist the refresh token so the next start can skip the browser.

    The file holds a live credential. It is written owner-only where the OS
    honours that, but it is not encrypted -- treat it like a password file.
    Newer code keeps logins in ``core.accounts`` instead; this stays for callers
    that have not moved yet.

    The write is atomic (temp file + ``os.replace``): a crash or a full disk
    half-way through used to leave a truncated file, which reads back as "no
    login" and silently lost the only copy of the rotated refresh token.
    """
    path = account_path(directory)
    payload = {
        "username": account.username,
        "uuid": account.uuid,
        "refresh_token": account.refresh_token,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps(payload, indent=2).encode("utf-8"))
    except OSError as exc:
        raise AuthError(
            f"Could not save the login to {path} ({exc.strerror or type(exc).__name__}). "
            "Check the folder is not read-only and the disk is not full."
        ) from exc
    return path


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` so readers see the old file or the new, never half.

    The temp file is made owner-only before it is filled, so the secret is
    never briefly world-readable. Raises OSError; callers wrap it.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            # Best effort. Windows ACLs do not map onto this and it is not fatal.
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        disk.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_account(directory: Path | str) -> Optional[Account]:
    """Read the saved account, or None if there is nothing usable saved.

    A missing, unreadable or malformed file all mean the same thing to the caller
    -- log in again -- so none of them raise. The returned account carries only
    the refresh token; pass it to ``refresh()`` to get a usable access token.
    """
    path = account_path(directory)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    if not isinstance(payload, dict) or not payload.get("refresh_token"):
        return None

    return Account(
        username=str(payload.get("username", "")),
        uuid=str(payload.get("uuid", "")),
        access_token="",
        refresh_token=str(payload["refresh_token"]),
    )


def clear_account(directory: Path | str) -> None:
    """Forget the saved login. Safe to call when nothing is saved."""
    try:
        account_path(directory).unlink(missing_ok=True)
    except OSError as exc:
        raise AuthError(f"Could not remove the saved login: {exc}") from exc


def login_or_refresh(
    client_id: str,
    directory: Path | str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    timeout: float = DEFAULT_TIMEOUT,
    open_browser: bool = True,
    on_status: Optional[StatusCallback] = None,
) -> Account:
    """Get a usable account: refresh the saved login, or sign in from scratch.

    This is the one the GUI should call. The result is always saved back, so the
    rotated refresh token is not lost.
    """
    saved = load_account(directory)
    if saved:
        if on_status:
            on_status(f"Restoring the saved login for {saved.username or 'your account'}")
        try:
            account = refresh(client_id, saved.refresh_token)
        except LoginRequired:
            # Expired or revoked. Fall through to a real login; the dead file is
            # replaced when that succeeds. AuthOffline and other AuthErrors
            # propagate and leave the saved login alone.
            pass
        else:
            _save_quietly(account, directory)
            return account

    account = login(
        client_id,
        redirect_uri=redirect_uri,
        timeout=timeout,
        open_browser=open_browser,
        on_status=on_status,
    )
    _save_quietly(account, directory)
    return account


def _save_quietly(account: Account, directory: Path | str) -> None:
    """Save a login that already worked; failing to save must not fail it.

    The person is signed in either way -- they would only have to sign in
    again next start -- so the error goes to the log, not the screen.
    """
    try:
        save_account(account, directory)
    except AuthError as exc:
        logging.getLogger(__name__).warning("Signed in, but the login was not saved: %s", exc)


def load_client_id(env_file: Path | str | None = None) -> Optional[str]:
    """Find the Azure client ID, from the environment or a .env file.

    Checks ``MAESTRO_CLIENT_ID`` then ``AZURE_CLIENT_ID`` in the environment, then
    the same two keys in ``env_file`` if one is given. Returns None when the ID has
    not been set up yet, which is the normal state until PLAN.md M0 is done.
    """
    for key in ("MAESTRO_CLIENT_ID", "AZURE_CLIENT_ID"):
        value = os.environ.get(key, "").strip()
        if value:
            return value

    if env_file is None:
        return None

    text = _read_text_any_encoding(Path(env_file).expanduser())
    if text is None:
        return None

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, _, value = line.partition("=")
        key = key.strip()
        # ".env" files are often written to be sourced by a shell.
        if key.startswith("export "):
            key = key[len("export "):].strip()

        if key in {"MAESTRO_CLIENT_ID", "AZURE_CLIENT_ID"}:
            return _unquote(value) or None

    return None


def _unquote(value: str) -> str:
    """Trim whitespace and one matching pair of surrounding quotes."""
    value = value.strip()
    for quote in ('"', "'"):
        if len(value) >= 2 and value.startswith(quote) and value.endswith(quote):
            return value[1:-1].strip()
    return value


def _read_text_any_encoding(path: Path) -> Optional[str]:
    """Read a text file whatever encoding it happens to be in.

    A .env file is written by whatever the person had to hand, and on Windows
    that is usually PowerShell, which does not write plain UTF-8:

    * ``Out-File`` and ``>`` in Windows PowerShell 5.1 write UTF-16 LE with a
      BOM. Decoding that as UTF-8 raises UnicodeDecodeError, which is a
      ValueError and so slipped straight past a bare ``except OSError``.
    * ``-Encoding utf8`` writes UTF-8 *with* a BOM. That decodes without
      complaint, but leaves a zero-width no-break space on the front of the
      first key, so ``MAESTRO_CLIENT_ID`` silently stops matching and the file
      looks empty of anything useful.

    So the bytes are sniffed for a BOM first, then tried as UTF-8, then as
    UTF-16 but only if they contain a NUL to justify it, and finally as latin-1,
    which cannot fail. Returns None only when the file cannot be read at all.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return None

    # Longest BOMs first: the UTF-32 LE mark starts with the UTF-16 LE one.
    for bom, encoding in (
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        if raw.startswith(bom):
            try:
                return raw[len(bom):].decode(encoding)
            except UnicodeDecodeError:
                break

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # No BOM and not UTF-8. Only try UTF-16 if the bytes actually look like it:
    # ``bytes.decode("utf-16")`` accepts *any* even-length input and happily
    # returns CJK nonsense, so trying it blind makes a single-byte file parse or
    # not depending on whether its length happens to be even. Real UTF-16 text in
    # the ASCII range is half NUL bytes; a NUL never appears in a single-byte
    # .env, so their presence is the thing worth branching on.
    if b"\x00" in raw:
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass

    # latin-1 maps every byte to a character, so this always returns something.
    # A binary file will produce nonsense, but nonsense that matches no key.
    return raw.decode("latin-1")
