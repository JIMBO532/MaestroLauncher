"""What every connection has in common, whoever opens it. No GUI imports.

minecraft-launcher-lib downloads the game and signs in without any time limit.
When a connection dies quietly -- the PC slept, the Wi-Fi changed -- Windows never
says so, and such a call would wait for ever with the launcher locked behind it.

urllib3 lets a program add socket options to all its connections, so a limit on
silence is set there. It only applies where no timeout was asked for: calls that
pass their own keep it.
"""

from __future__ import annotations

import socket
import ssl
import sys
from typing import Optional

import requests
from urllib3.connection import HTTPConnection
from urllib3.exceptions import HTTPError, SSLError

# What a lost connection raises. The library reads some downloads underneath
# requests, where urllib3's own errors come through untranslated.
NETWORK_ERRORS = (requests.RequestException, HTTPError)

# Silence, not duration: a slow download that still moves is never cut off.
STALL_SECONDS = 60


def limit_stalls(seconds: float = STALL_SECONDS) -> None:
    """Make connections without a timeout fail after this much silence."""
    if sys.platform != "win32":
        return  # Elsewhere the option takes a struct, and this launcher is for Windows.
    option = socket.SO_RCVTIMEO
    # Changed in place: urllib3 took this very list as its default argument.
    options = HTTPConnection.default_socket_options
    options[:] = [entry for entry in options if entry[1] != option]
    options.append((socket.SOL_SOCKET, option, int(seconds * 1000)))


limit_stalls()


# --- saying what is wrong ------------------------------------------------------

_CHECK = "Check your internet connection and try again."
_SIGN_IN = (
    "Your internet connection seems to want you to sign in first, as hotel and cafe Wi-Fi "
    "does. Open any web page in your browser, then try again."
)
_PROXY = (
    "Windows sends your internet connection through a proxy that isn't answering. Check "
    "Settings > Network & internet > Proxy, then try again."
)
_CLOCK = (
    "The internet connection can't be trusted because this PC's date or time looks wrong. "
    "Set it in Settings > Time & language, then try again."
)


class WebPage(Exception):
    """A web page came back where data was expected, most likely from the Wi-Fi itself."""


def is_web_page(response: requests.Response) -> bool:
    """Whether this is a page for people. Nothing the launcher asks for ever is."""
    kind = str(response.headers.get("Content-Type") or "").lower()
    return response.status_code == 511 or kind.startswith(("text/html", "application/xhtml"))


def length(response: requests.Response) -> int:
    """How much is coming, for a progress bar. 0 when the server doesn't say, or says nonsense."""
    said = str(response.headers.get("Content-Length") or "")
    return int(said) if said.isdecimal() else 0


def explain(exc: Optional[BaseException]) -> str:
    """What to do about a failed connection, in one or two plain sentences."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, requests.exceptions.ProxyError):
            return _PROXY
        if isinstance(exc, (requests.exceptions.SSLError, SSLError, ssl.SSLError)):
            text = str(exc)
            return _CLOCK if "not yet valid" in text or "has expired" in text else _SIGN_IN
        if isinstance(exc, (WebPage, requests.exceptions.JSONDecodeError)):
            return _SIGN_IN
        exc = exc.__cause__ or exc.__context__
    return _CHECK
