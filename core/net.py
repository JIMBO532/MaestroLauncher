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
import sys

import requests
from urllib3.connection import HTTPConnection
from urllib3.exceptions import HTTPError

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
