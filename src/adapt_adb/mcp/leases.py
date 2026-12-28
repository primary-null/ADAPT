"""Per-phone leases shared by every ADAPT MCP server of this user on this computer.

Each AI session starts its own `adapt mcp` process, so two agents can act on one phone at once.
A tool that acts on the phone first takes that phone's lease; while another live session holds it,
the call is refused with `device_busy` before any adb command reaches the phone. Read-only tools
never take or check a lease.

Agents that share one session (a lead and its subagents) share its `adapt mcp` process too. An
acting call may therefore name its `agent`: the lease then belongs to that agent, and a call in the
same session under another name, or none, is refused while it lasts. A named agent may take over a
lease the session holds without a name, so a lead can hand the phone to an agent at once.

Files (per-user state directory, `leases/`):

- `<key>.json`: the lease. `<key>` is the first 16 hex digits of SHA-256 of the phone key (the
  hardware serial when known), so no serial or address appears in a file name. Contents: holder id
  (random per server), pid, the agent's name if it gave one, client name and version from the MCP `initialize`, `started_at`,
  `last_used` and `expires_at` (Unix seconds). No serial, transport name or address is written.
- `<key>.lock`: an empty file that is never deleted. Every read-decide-write of the lease happens
  while holding an OS byte-range lock on it (`msvcrt.locking` on Windows, `flock` elsewhere). The
  OS drops that lock when its process ends, so a crash can never leave the phone locked.

A lease is live while `expires_at` is in the future and its holder's process is alive. An expired
lease, or one whose process has ended, is taken over. Because the takeover (re-read, decide,
replace) runs under the lock, two servers that find the same stale lease at once cannot both win:
the second one re-reads the first one's fresh lease and is refused.

`ADAPT_DEVICE_LEASES=0` turns leasing off (for people who run one agent at a time).
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

ENV_VAR = "ADAPT_DEVICE_LEASES"
LEASE_TTL_SECONDS = 60
# While an acting call runs its lease is reserved for this long beyond the TTL (the call's own limit).
DEFAULT_CALL_SECONDS = 90
LOCK_WAIT_SECONDS = 2.0
MAX_LEASE_BYTES = 4096
_MAX_CLIENT_CHARS = 64
_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_LOG = logging.getLogger("adapt_adb.mcp.leases")


def leases_enabled(environ: dict[str, str] | None = None) -> bool:
    """False when `ADAPT_DEVICE_LEASES` is 0, false, no or off."""
    value = (os.environ if environ is None else environ).get(ENV_VAR, "")
    return value.strip().lower() not in _OFF_VALUES


def default_lease_dir() -> Path:
    """`%LOCALAPPDATA%\\adapt\\leases` on Windows, `$XDG_STATE_HOME/adapt/leases` elsewhere.

    The same per-user root `dev_options_apply` keeps its snapshots under.
    """
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return root / "adapt" / "leases"


def key_digest(phone_key: str) -> str:
    """The file stem for a phone key: never the serial itself."""
    return hashlib.sha256(phone_key.encode("utf-8")).hexdigest()[:16]


def clean_client_text(value: Any) -> str:
    """A client name or version made safe to store and show: no control characters, bounded."""
    text = _CONTROL_RE.sub(" ", str(value or "")).strip()
    return text[:_MAX_CLIENT_CHARS]


# ---------------------------------------------------------------------------
# Process liveness
# ---------------------------------------------------------------------------

def pid_alive(pid: Any) -> bool:
    """Whether a process with this id runs on this computer. Unknown counts as alive."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists, owned by someone else
    except OSError:
        return True
    return True


def _pid_alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_invalid_parameter = 87
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # No such process; access denied means it exists but belongs to another account.
        return ctypes.get_last_error() != error_invalid_parameter
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


# ---------------------------------------------------------------------------
# Cross-process lock on one phone's lease
# ---------------------------------------------------------------------------

class LeaseLockTimeout(Exception):
    """The lease's lock stayed held by another server for longer than `LOCK_WAIT_SECONDS`."""

    failure_id = "device.busy"


def _try_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _locked(path: Path, wait_s: float) -> Iterator[None]:
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise LeaseLockTimeout(str(path.name))
            time.sleep(0.01)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Lease manager (one per MCP server)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Holder:
    """Who holds a phone that this session was refused."""

    client: str
    since: str
    expires_in_s: int
    agent: str = ""
    same_session: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"client": self.client, **({"agent": self.agent} if self.agent else {}), "since": self.since,
                "expires_in_s": self.expires_in_s}


def _iso(stamp: Any) -> str:
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return "unknown"
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))


class LeaseManager:
    """Takes, renews and releases this server's phone leases."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        holder_id: str | None = None,
        pid: int | None = None,
        clock: Callable[[], float] = time.time,
        ttl_s: float = LEASE_TTL_SECONDS,
        lock_wait_s: float = LOCK_WAIT_SECONDS,
        alive: Callable[[Any], bool] | None = None,
    ) -> None:
        self.directory = Path(directory) if directory is not None else default_lease_dir()
        self.holder_id = holder_id or secrets.token_hex(8)
        self.pid = os.getpid() if pid is None else pid
        self.clock = clock
        self.ttl_s = ttl_s
        self.lock_wait_s = lock_wait_s
        self.alive = alive or pid_alive
        self.client_name = "unknown"
        self.client_version = ""
        self._held: set[str] = set()
        self._mutex = threading.Lock()
        self._atexit_registered = False

    # -- identity ---------------------------------------------------------

    def set_client(self, name: Any, version: Any = "") -> None:
        """Record the MCP client's own name and version (from `initialize`)."""
        cleaned = clean_client_text(name)
        if cleaned:
            self.client_name = cleaned
            self.client_version = clean_client_text(version)

    @property
    def held_keys(self) -> frozenset[str]:
        with self._mutex:
            return frozenset(self._held)

    # -- files ------------------------------------------------------------

    def _paths(self, phone_key: str) -> tuple[Path, Path]:
        stem = key_digest(phone_key)
        return self.directory / f"{stem}.json", self.directory / f"{stem}.lock"

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        """The lease record, or None when there is none or it is unreadable (treated as free)."""
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_LEASE_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError:
            return None
        if len(raw) > MAX_LEASE_BYTES:
            return None
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def _record(self, now: float, started_at: float, hold_s: float, agent: str = "") -> dict[str, Any]:
        return {
            "holder": self.holder_id,
            "pid": self.pid,
            **({"agent": agent} if agent else {}),
            "client": {"name": self.client_name, "version": self.client_version},
            "started_at": started_at,
            "last_used": now,
            "expires_at": now + hold_s,
        }

    def _write_new(self, path: Path, record: dict[str, Any]) -> None:
        """Create the lease file; fails if one appeared (it cannot while the lock is held)."""
        data = json.dumps(record).encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def _replace(self, path: Path, record: dict[str, Any]) -> None:
        """Replace the lease file in one step: a reader sees the old or the new record, never a mix."""
        tmp = path.with_name(f".{path.stem}.{self.holder_id}.{secrets.token_hex(4)}.tmp")
        with open(tmp, "wb") as handle:
            handle.write(json.dumps(record).encode("utf-8"))
        try:
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    # Windows: another program (an indexer, antivirus) has the file open briefly.
                    if attempt == 4:
                        raise
                    time.sleep(0.02)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()

    def _is_live(self, record: dict[str, Any], now: float, *, max_hold_s: float) -> bool:
        expires = record.get("expires_at")
        if not isinstance(expires, (int, float)) or isinstance(expires, bool):
            return False
        if expires <= now or expires > now + max_hold_s:
            # Expired, or a date further ahead than any lease is ever written (clock moved back).
            return False
        return bool(self.alive(record.get("pid")))

    def _holder(self, record: dict[str, Any], now: float) -> Holder:
        client = record.get("client") if isinstance(record.get("client"), dict) else {}
        name = clean_client_text(client.get("name")) or "unknown"
        version = clean_client_text(client.get("version"))
        label = f"{name} {version}".strip()
        expires = record.get("expires_at")
        remaining = int(max(0, expires - now) + 0.999) if isinstance(expires, (int, float)) else self.ttl_s
        return Holder(client=label, since=_iso(record.get("started_at")), expires_in_s=int(remaining),
                      agent=clean_client_text(record.get("agent")), same_session=record.get("holder") == self.holder_id)

    # -- operations -------------------------------------------------------

    def acquire(self, phone_key: str, *, call_s: float = DEFAULT_CALL_SECONDS, agent: str = "") -> Holder | None:
        """Take or renew this phone's lease for a call of up to `call_s` seconds, for `agent` if named.

        Returns None when this session (and agent) now holds it, or the other live holder (nothing changed).
        Raises OSError when the lease folder cannot be used, `LeaseLockTimeout` when another
        server kept the lock for too long.
        """
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path, lock = self._paths(phone_key)
        hold_s = self.ttl_s + max(0.0, float(call_s))
        with _locked(lock, self.lock_wait_s):
            now = self.clock()
            record = self._read(path)
            if record is not None and record.get("holder") == self.holder_id:
                held_by = clean_client_text(record.get("agent"))
                if held_by not in ("", agent) and self._is_live(record, now, max_hold_s=self._max_hold(hold_s)):
                    return self._holder(record, now)
                started = record.get("started_at")
                started = started if held_by == agent and isinstance(started, (int, float)) else now
                self._replace(path, self._record(now, started, hold_s, agent))
            elif record is not None and self._is_live(record, now, max_hold_s=self._max_hold(hold_s)):
                return self._holder(record, now)
            elif path.exists():
                self._replace(path, self._record(now, now, hold_s, agent))  # expired, ended or unreadable: take over
            else:
                self._write_new(path, self._record(now, now, hold_s, agent))
        with self._mutex:
            self._held.add(phone_key)
            if not self._atexit_registered:
                atexit.register(self.release_all)
                self._atexit_registered = True
        return None

    def _max_hold(self, hold_s: float) -> float:
        # The longest reservation any server writes: TTL plus the longest call (a slow paced `type`).
        return max(hold_s, self.ttl_s + 1200.0) + 5.0

    def finish(self, phone_key: str) -> None:
        """The acting call ended: keep the lease for the TTL from now, if this session still holds it."""
        path, lock = self._paths(phone_key)
        try:
            with _locked(lock, self.lock_wait_s):
                record = self._read(path)
                if record is None or record.get("holder") != self.holder_id:
                    with self._mutex:
                        self._held.discard(phone_key)
                    return
                now = self.clock()
                started = record.get("started_at")
                started = started if isinstance(started, (int, float)) else now
                self._replace(path, self._record(now, started, self.ttl_s, clean_client_text(record.get("agent"))))
        except (OSError, LeaseLockTimeout):
            _LOG.warning("Could not renew a device lease; it expires on its own.")

    def release(self, phone_key: str) -> None:
        """Remove this session's lease on one phone (another session's lease is left alone)."""
        path, lock = self._paths(phone_key)
        try:
            with _locked(lock, self.lock_wait_s):
                record = self._read(path)
                if record is not None and record.get("holder") == self.holder_id:
                    path.unlink()
        except (OSError, LeaseLockTimeout):
            pass  # best effort: the lease expires on its own
        finally:
            with self._mutex:
                self._held.discard(phone_key)

    def release_all(self) -> None:
        """Release every lease this session holds. Never raises, never waits long."""
        for key in sorted(self.held_keys):
            try:
                self.release(key)
            except Exception:  # noqa: BLE001 - shutdown must not fail on a lease
                pass


def install_sigterm_release(manager: LeaseManager) -> Callable[[], None] | None:
    """Best effort: release this server's leases when it is sent SIGTERM, then exit.

    Returns a function that puts the previous handler back, or None when nothing was installed
    (not the main thread, or SIGTERM already has a handler; `atexit` still releases on exit).
    """
    import signal

    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is None or threading.current_thread() is not threading.main_thread():
        return None
    try:
        previous = signal.getsignal(sigterm)
    except (ValueError, OSError):
        return None
    if previous not in (signal.SIG_DFL, None):
        return None

    def _handler(signum: int, frame: Any) -> None:
        manager.release_all()
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sigterm, signal.SIG_DFL)
        sys.exit(128 + int(signum))

    try:
        signal.signal(sigterm, _handler)
    except (ValueError, OSError):
        return None

    def _restore() -> None:
        with contextlib.suppress(ValueError, OSError, TypeError):
            if signal.getsignal(sigterm) is _handler:
                signal.signal(sigterm, previous if previous is not None else signal.SIG_DFL)

    return _restore
