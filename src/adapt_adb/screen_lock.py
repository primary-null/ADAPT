"""Says when a flow stopped because the phone was locked or its screen was off.

A locked phone still opens apps, but behind the lock screen, so a step only sees that its text never
appeared. The phone is asked after a step failed, never before: an app may show itself over the lock.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from adapt_adb.app_evidence import _guard_and_run

REASONS = {"locked": "The phone is locked. Unlock it and keep its screen on, then try again.",
           "screen_off": "The phone's screen is off. Turn it on, then try again."}
SHORT = {"locked": "the phone was locked", "screen_off": "the phone's screen was off"}


def parse_lock(policy: str, power: str) -> str | None:
    """locked, screen_off or None, from `dumpsys window policy` and `dumpsys power`."""
    showing = re.findall(r"(?m)^\s*showing=(true|false)\s*$", policy)
    covered = re.search(r"(?m)^\s*occluded=true\s*$", policy)  # an app is shown over the lock screen
    if "true" in showing and not covered:
        return "locked"
    wake = re.findall(r"(?m)^\s*mWakefulness=([A-Za-z]+)\s*$", power)
    return "screen_off" if wake and "Awake" not in wake else None


def phone_state(adb: Path, serial: str) -> str | None:
    """locked, screen_off, or None when the screen is usable or the phone did not say."""
    def read(*what: str) -> str:
        found = _guard_and_run(adb, serial, ["shell", "dumpsys", *what], runner=subprocess.run, timeout=10, preflight_checked=[True])
        return found["stdout"].replace("\r\n", "\n") if found["status"] == "observed" else ""

    try:
        return parse_lock(read("window", "policy"), read("power"))
    except Exception:  # noqa: BLE001 - the step has already failed, and its own reason stands
        return None


def explain(report: dict[str, Any], adb: Path, serial: str) -> dict[str, Any]:
    """The report of `flow.run_steps`, with the reason first when a locked phone stopped it."""
    if report["status"] != "failed":
        return report
    state = phone_state(adb, serial)
    if state is None:
        return report
    return {**report, "phone_state": state, "reason": f"{REASONS[state]} {report['reason'] or ''}".strip()}
