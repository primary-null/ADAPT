"""After an install on one phone: which other connected phones have the same app.

Only reads: one `pm path` on each other phone. Anything that goes wrong means no hint, because the
install itself succeeded.
"""

from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path
from typing import Any

from adapt_adb import native_check
from adapt_adb.adb import AdbProbeError
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.mcp import tools as _t
from adapt_adb.safety import SafetyError, is_package_name

MAX_PHONES = 6
TIMEOUT_SECONDS = 5
HINT = "These connected phones have this app too and keep the build they had. To update them, pass `devices`, if the user wants that."


def package_of(apk: str) -> str | None:
    """The application ID inside an APK, or None when ADAPT cannot read it."""
    try:
        with zipfile.ZipFile(Path(apk)) as archive, archive.open("AndroidManifest.xml") as stream:
            package = native_check._manifest(stream.read(native_check.MAX_MANIFEST_BYTES))["package"]
    except Exception:  # noqa: BLE001 - a damaged or unusual file only costs the hint
        return None
    return package if is_package_name(package) else None


def others_with_app(adb_path: Path, installed_on: str, package: str) -> list[str]:
    """Ready phones other than `installed_on` that have `package`, each once."""
    records = [item for item in _t.list_connected_devices(adb_path) if item.get("state") == "device"]
    seen = {_t.phone_key(adb_path, item) for item in records if item["device"] == installed_on}
    found: list[str] = []
    for item in records:
        phone = _t.phone_key(adb_path, item)
        if phone in seen:
            continue
        if len(seen) > MAX_PHONES:
            break
        seen.add(phone)
        try:
            answer = _t.run_adb(adb_path, ["shell", "pm", "path", package], serial=item["device"], timeout=TIMEOUT_SECONDS)
        except (subprocess.SubprocessError, OSError, SafetyError):
            continue
        if answer.returncode == 0 and (answer.stdout or "").startswith("package:"):
            found.append(item["device"])
    return found


def add(payload: dict[str, Any], apk: str, notes: _t.CallNotes) -> dict[str, Any]:
    """`payload` of a successful one-phone install, plus the other phones that have the app."""
    if not payload.get("ok") or "results" in payload or notes.adb_path is None or len(notes.devices) != 1:
        return payload
    package = package_of(apk)
    if package is None:
        return payload
    try:
        others = others_with_app(notes.adb_path, notes.devices[0], package)
    except (AdbProbeError, UnsafeAdbServerError, SafetyError, subprocess.SubprocessError, OSError, ValueError):
        return payload
    return {**payload, "also_installed_on": others, "hint": HINT} if others else payload
