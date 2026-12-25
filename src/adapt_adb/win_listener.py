"""Who listens on a local TCP port, asked from Windows directly instead of through other programs.

ADAPT checks the shared adb server before every adb command. `netstat` and PowerShell give the
same facts but cost tens of milliseconds to seconds each. Both functions are read-only and
return None whenever Windows does not give a complete answer; the caller then falls back to the
slower programs, so a failure here never makes a check weaker.
"""

from __future__ import annotations

import ctypes
import struct
import sys
from pathlib import Path
from typing import Any

_ERROR_INSUFFICIENT_BUFFER = 122
_TCP_TABLE_OWNER_PID_LISTENER = 3
AF_INET = 2
AF_INET6 = 23
# Row layouts of MIB_TCPROW_OWNER_PID and MIB_TCP6ROW_OWNER_PID (every field is a DWORD, except
# the two 16-byte IPv6 addresses): row size, offset of the local port, offset of the PID.
_ROW_LAYOUTS = {AF_INET: (24, 8, 20), AF_INET6: (56, 20, 52)}

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_MAX_PATH_CHARS = 32768


def parse_listener_table(raw: bytes, family: int, port: int) -> list[int] | None:
    """PIDs listening on `port` in one Windows listener table; None when the table is malformed."""
    size, port_at, pid_at = _ROW_LAYOUTS[family]
    if len(raw) < 4:
        return None
    (count,) = struct.unpack_from("<I", raw, 0)
    if len(raw) < 4 + count * size:
        return None
    pids: list[int] = []
    for index in range(count):
        row = 4 + index * size
        # The port is in network byte order in the first two bytes of its DWORD.
        (row_port,) = struct.unpack_from(">H", raw, row + port_at)
        if row_port == port:
            pids.append(struct.unpack_from("<I", raw, row + pid_at)[0])
    return pids


def _read_listener_table(family: int) -> bytes | None:
    from ctypes import wintypes

    get_table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable  # type: ignore[attr-defined]
    get_table.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
        wintypes.ULONG, ctypes.c_int, wintypes.ULONG,
    ]
    get_table.restype = wintypes.DWORD
    size = wintypes.DWORD(0)
    buffer: Any = None
    for _ in range(5):  # the table can grow between the size query and the read
        status = get_table(buffer, ctypes.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if status == 0 and buffer is not None:
            return bytes(buffer.raw)
        if status != _ERROR_INSUFFICIENT_BUFFER:
            return None
        size.value += 1024
        buffer = ctypes.create_string_buffer(size.value)
    return None


def listener_pids(port: int) -> list[int] | None:
    """Every PID listening on `port` (IPv4 and IPv6, any address), or None when Windows cannot say."""
    if sys.platform != "win32":
        return None
    found: set[int] = set()
    try:
        for family in (AF_INET, AF_INET6):
            raw = _read_listener_table(family)
            pids = None if raw is None else parse_listener_table(raw, family, port)
            if pids is None:
                return None
            found.update(pids)
    except (AttributeError, OSError, ValueError, struct.error):
        return None
    return sorted(found)


def process_owner(pid: int) -> tuple[Path, str, str] | None:
    """`(executable, domain, user)` of one process, or None unless all three are known.

    The account comes from the process token. Windows refuses that for most processes of other
    users and for elevated ones, which gives None.
    """
    if sys.platform != "win32" or pid <= 0:
        return None
    try:
        return _process_owner(pid)
    except (AttributeError, OSError, ValueError):
        return None


def _process_owner(pid: int) -> tuple[Path, str, str] | None:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
    advapi32 = ctypes.WinDLL("advapi32")  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.LookupAccountSidW.restype = wintypes.BOOL

    process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return None
    token = wintypes.HANDLE()
    try:
        length = wintypes.DWORD(_MAX_PATH_CHARS)
        path = ctypes.create_unicode_buffer(length.value)
        if not kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(length)) or not path.value:
            return None
        if not advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
            return None
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value < ctypes.sizeof(ctypes.c_void_p):
            return None
        info = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, info, needed, ctypes.byref(needed)):
            return None
        # TOKEN_USER starts with a pointer to the account's SID, which lives in the same buffer.
        sid = ctypes.c_void_p.from_buffer(info)
        name_len, domain_len = wintypes.DWORD(257), wintypes.DWORD(257)
        name = ctypes.create_unicode_buffer(name_len.value)
        domain = ctypes.create_unicode_buffer(domain_len.value)
        kind = ctypes.c_int()
        if not advapi32.LookupAccountSidW(
            None, sid, name, ctypes.byref(name_len), domain, ctypes.byref(domain_len), ctypes.byref(kind)
        ):
            return None
        if not name.value or not domain.value:
            return None
        return Path(path.value), domain.value, name.value
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(process)
