"""ADAPT's own small programs for the phone: check the packaged jar, copy it once, never trust it blindly.

Used by the screen reader (`render/ui_bridge.py`) and the two-finger touch (`touch.py`). Each lives
in its own folder under `resources/` with its Java source, the jar built from it and `build.json`,
which binds both by SHA-256. On the phone a jar is `/data/local/tmp/<name>-<first 12 hex digits>.jar`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REMOTE_DIR = "/data/local/tmp"
_SHA_RE = re.compile(r"[0-9a-f]{64}")
# Device output is UTF-8; decode it as such on every host (not the Windows locale codec).
_TEXT_DECODE: dict[str, Any] = {"text": True, "encoding": "utf-8", "errors": "replace"}


class HelperBundleError(RuntimeError):
    """The packaged jar does not match its build receipt (or is missing)."""

    failure_id = "adb.helper_bundle_invalid"


class HelperCopyError(RuntimeError):
    """The jar could not be put on the phone."""

    failure_id = "adb.helper_copy_failed"

    def __init__(self, message: str, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class HelperBundle:
    jar: Path
    sha256: str
    size: int
    name: str = "adapt-ui-bridge"

    @property
    def remote_path(self) -> str:
        return f"{REMOTE_DIR}/{self.name}-{self.sha256[:12]}.jar"


def load(resource: Path, name: str, source_name: str, entry: str) -> HelperBundle:
    """The packaged helper, after checking jar and source against `build.json`."""
    try:
        receipt = json.loads((resource / "build.json").read_text(encoding="utf-8"))
        jar = resource / f"{name}.jar"
        data = jar.read_bytes()
        jar_sha = hashlib.sha256(data).hexdigest()
        source_sha = hashlib.sha256((resource / source_name).read_bytes()).hexdigest()
        matches = receipt.get("entry", entry) == entry and jar_sha == receipt["jar_sha256"] and source_sha == receipt["source_sha256"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HelperBundleError("The bundled helper or its build receipt is missing or unreadable.") from exc
    if not matches:
        raise HelperBundleError("The bundled helper does not match its build receipt.")
    return HelperBundle(jar=jar, sha256=jar_sha, size=len(data), name=name)


# (serial, remote path) pairs whose jar this process has already checked on the device.
VERIFIED: set[tuple[str, str]] = set()


def _device_sha(adb_path: Path, serial: str, remote: str, runner: Any) -> str | None:
    try:
        proc = runner([str(adb_path), "-s", serial, "shell", "sha256sum", remote],
                      capture_output=True, **_TEXT_DECODE, check=False, timeout=10)
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    first = (proc.stdout or "").strip().split()
    return first[0].lower() if first and _SHA_RE.fullmatch(first[0].lower()) else None


def ensure(adb_path: Path, serial: str, runner: Any, bundle: HelperBundle, what: str) -> bool:
    """Make sure the jar is on the device; return True when it had to be copied.

    A read-only `sha256sum` decides; the jar is pushed only when it is absent or different,
    and the copy is checked again after the push. `what` names the helper in an error.
    """
    key = (serial, bundle.remote_path)
    if key in VERIFIED:
        return False
    if _device_sha(adb_path, serial, bundle.remote_path, runner) == bundle.sha256:
        VERIFIED.add(key)
        return False
    try:
        proc = runner([str(adb_path), "-s", serial, "push", str(bundle.jar), bundle.remote_path],
                      capture_output=True, **_TEXT_DECODE, check=False, timeout=30)
    except subprocess.TimeoutExpired:
        raise HelperCopyError(f"Copying {what} to the phone timed out.") from None
    if proc.returncode != 0:
        raise HelperCopyError(f"Copying {what} to the phone failed.", proc.returncode)
    if _device_sha(adb_path, serial, bundle.remote_path, runner) != bundle.sha256:
        raise HelperCopyError(f"The copy of {what} on the phone does not match the bundled one.")
    VERIFIED.add(key)
    return True


def forget(serial: str, bundle: HelperBundle) -> None:
    """Check the jar on the phone again next time (it vanished, for example)."""
    VERIFIED.discard((serial, bundle.remote_path))
