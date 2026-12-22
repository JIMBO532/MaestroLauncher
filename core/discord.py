"""Shows the running game as the player's Discord status, through Discord's own local pipe.

Off until the player turns it on, silent when Discord is not running. Only the
Minecraft version, the loader and the start time are sent: never a server, a
world, a modpack's name or anything about the account.
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
import threading
import time
import uuid
from typing import Any, BinaryIO, Callable, Optional

LOG = logging.getLogger("maestro.discord")

PIPES = tuple(rf"\\?\pipe\discord-ipc-{number}" for number in range(10))
HANDSHAKE, FRAME, CLOSE, PING, PONG = range(5)
MAX_REPLY = 64 * 1024
TICK_SECONDS = 5.0
CHANGE_GAP_SECONDS = 15.0  # Discord takes five updates in twenty seconds.
RETRY_SECONDS = 60.0  # Discord may be started later.
_CLIENT_ID = re.compile(r"[0-9]{17,20}")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z_+. \-]{0,40}")

LOADERS = {"vanilla": "Vanilla", "fabric": "Fabric", "optimized": "Fabric", "modpack": "Modpack",
           "quilt": "Quilt", "forge": "Forge", "neoforge": "NeoForge"}


def valid_client_id(value: object) -> bool:
    return isinstance(value, str) and bool(_CLIENT_ID.fullmatch(value))


def activity(version: object, loader: object, started: float) -> dict[str, Any]:
    """What Discord is told about one running game."""
    known = isinstance(version, str) and _VERSION.fullmatch(version)
    return {
        "details": f"Playing {version}" if known else "Playing Minecraft",
        "state": LOADERS.get(loader, "Modded") if isinstance(loader, str) else "Modded",
        "timestamps": {"start": int(started)},
    }


def find_pipe() -> Optional[BinaryIO]:
    for name in PIPES:
        try:
            return open(name, "r+b", buffering=0)  # noqa: SIM115 -- closed by Status
        except (OSError, ValueError):
            continue
    return None


class Status:
    """Keeps Discord in step with ``current()``: an :func:`activity`, or None while nothing runs."""

    def __init__(
        self, client_id: str, current: Callable[[], Optional[dict[str, Any]]],
        connect: Callable[[], Optional[BinaryIO]] = find_pipe, clock: Callable[[], float] = time.monotonic,
        tick: float = TICK_SECONDS,
    ) -> None:
        self._client_id, self._current, self._connect, self._clock, self._tick = client_id, current, connect, clock, tick
        self._lock = threading.Lock()
        self._changed = threading.Event()
        self._on = self._stopped = False
        self._thread: Optional[threading.Thread] = None
        self._pipe: Optional[BinaryIO] = None  # this and the rest: only touched by the thread
        self._shown: Optional[dict[str, Any]] = None
        self._sent_at = self._tried_at = float("-inf")

    @property
    def available(self) -> bool:
        return valid_client_id(self._client_id)

    def set_enabled(self, on: bool) -> None:
        with self._lock:
            self._on = on and self.available
            if self._on and self._thread is None and not self._stopped:
                self._thread = threading.Thread(target=self._run, name="maestro-discord", daemon=True)
                self._thread.start()
        self._changed.set()

    def stop(self, wait: float = 1.0) -> None:
        """Take the status away and end."""
        with self._lock:
            self._on, self._stopped, thread = False, True, self._thread
        self._changed.set()
        if thread is not None:
            thread.join(wait)

    def _run(self) -> None:
        while True:
            self._changed.wait(self._tick if self._on else None)
            self._changed.clear()
            try:
                self._step()
            except Exception as exc:  # noqa: BLE001 -- a status is never worth more than a log line
                LOG.info("Discord did not take the status (%s).", type(exc).__name__)
                self._hang_up()
            if self._stopped:
                return

    def _step(self) -> None:
        if not self._on:
            if self._pipe is not None and self._shown is not None:
                self._send(None)
            self._hang_up()
            self._tried_at = float("-inf")
            return
        wanted, now = self._current(), self._clock()
        if self._pipe is None:
            if wanted is None or now - self._tried_at < RETRY_SECONDS:
                return  # Discord hears nothing until there is something to show.
            self._tried_at = now
            self._pipe = self._connect()
            if self._pipe is None:
                return
            self._write(HANDSHAKE, {"v": 1, "client_id": self._client_id})
            self._answer()
        if wanted != self._shown and now - self._sent_at >= CHANGE_GAP_SECONDS:
            self._send(wanted)
            self._sent_at = now

    def _send(self, wanted: Optional[dict[str, Any]]) -> None:
        self._write(FRAME, {
            "cmd": "SET_ACTIVITY", "args": {"pid": os.getpid(), "activity": wanted}, "nonce": str(uuid.uuid4()),
        })
        self._answer()
        self._shown = wanted

    def _write(self, kind: int, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._pipe.write(struct.pack("<II", kind, len(body)) + body)  # type: ignore[union-attr]

    def _answer(self) -> None:
        """Wait for Discord's reply; anything but an ordinary one ends the connection."""
        for _turn in range(10):
            kind, size = struct.unpack("<II", self._read(8))
            if size > MAX_REPLY:
                raise ValueError("reply too long")
            body = self._read(size)
            if kind == PING:
                self._write(PONG, json.loads(body))
            elif kind == FRAME:
                if json.loads(body).get("evt") == "ERROR":
                    raise ValueError("refused")
                return
            else:
                raise ConnectionError("closed")
        raise ValueError("no answer")

    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            part = self._pipe.read(size - len(data))  # type: ignore[union-attr]
            if not part:
                raise ConnectionError("closed")
            data += part
        return data

    def _hang_up(self) -> None:
        pipe, self._pipe, self._shown = self._pipe, None, None
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
