"""Which TCP connections another process has open, from Windows' own table.

The one sign of leaving a Minecraft server that every version gives: pressing
Disconnect logs nothing. Only the running game this launcher started is asked
about, nothing is sent anywhere, and what is found is never logged.
"""

from __future__ import annotations

import ctypes
import socket
import struct
import sys
from typing import Optional

# (this side's port, the other side's address, the other side's port)
Connection = tuple[int, str, int]

_OWNER_PID_CONNECTIONS = 4  # TCP_TABLE_OWNER_PID_CONNECTIONS
_ESTABLISHED = 5
_ERROR_INSUFFICIENT_BUFFER = 122
# state, local address, local port, remote address, remote port, pid
_ROW_V4 = struct.Struct("=I4s4s4s4sI")
# local address, scope, port, remote address, scope, port, state, pid
_ROW_V6 = struct.Struct("=16sI4s16sI4sII")


def _table(family: int) -> bytes:
    """The raw connection table for one address family. Raises OSError."""
    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32,
    ]
    query.restype = ctypes.c_uint32
    size = ctypes.c_uint32(64 * 1024)
    for _ in range(5):  # It can grow between being measured and being read.
        buffer = ctypes.create_string_buffer(size.value)
        code = query(buffer, ctypes.byref(size), 0, family, _OWNER_PID_CONNECTIONS, 0)
        if code == 0:
            return buffer.raw
        if code != _ERROR_INSUFFICIENT_BUFFER:
            break
        size.value += 8 * 1024
    raise OSError(code, "GetExtendedTcpTable failed")


def _tables() -> tuple[bytes, bytes]:
    return _table(socket.AF_INET), _table(socket.AF_INET6)


def _port(raw: bytes) -> int:
    return int.from_bytes(raw[:2], "big")


def established(pid: int) -> Optional[frozenset[Connection]]:
    """The open connections of one process, or None when Windows cannot say.

    Leaves out a process talking to itself, as Java does to wake its own threads.
    """
    if sys.platform != "win32":
        return None
    try:
        v4, v6 = _tables()
        found: set[Connection] = set()
        for state, _here, port, there, their_port, owner in _rows(_ROW_V4, v4):
            if owner == pid and state == _ESTABLISHED:
                found.add((_port(port), socket.inet_ntop(socket.AF_INET, there), _port(their_port)))
        for _here, _, port, there, _, their_port, state, owner in _rows(_ROW_V6, v6):
            if owner == pid and state == _ESTABLISHED:
                found.add((_port(port), socket.inet_ntop(socket.AF_INET6, there), _port(their_port)))
    except (OSError, AttributeError, ValueError, struct.error):
        return None
    own_ports = {connection[0] for connection in found}
    return frozenset(c for c in found if not (c[1] in ("127.0.0.1", "::1") and c[2] in own_ports))


def _rows(row: struct.Struct, table: bytes):
    count = int.from_bytes(table[:4], sys.byteorder)
    return (row.unpack_from(table, 4 + index * row.size) for index in range(count))
