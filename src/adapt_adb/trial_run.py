"""Run one journey twice, change one setting in between, and always put it back.

`run_trial` owns the order: run, save the original, change, run again, restore. The save, the
change, the readback and the restore are the `dev-options` transaction, so its snapshot is also
the recovery file and `adapt dev-options restore` is the recovery command. What a run does is the
caller's: `run_trial` only needs a callable that returns an outcome.

An outcome is a dict with `status` ("passed" or anything else) and, where known, `steps_run`,
`steps_total`, `duration_ms`, `failed_step`, `reason` and `crash` (with `kind`).

The caller holds the phone with `reserve` for the whole trial. The settings lock is not
re-entrant, so every transaction in here passes `locked_for`. Flow steps never take that lock.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Self

from adapt_adb import dev_options
from adapt_adb import dev_profiles as prof
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.dev_options import DeviceIdentity, DevOptionsError
from adapt_adb.failure_report import classify, tagged

MAX_REASON_CHARS = 300
MAX_FOLDER_FILES = 200
RESTORE_ATTEMPTS = 3
LEASE_SECONDS = 600
SLOWER_MS = 2000  # with twice the time: smaller gaps are normal between two runs
EXIT_CODES = {
    "passed": 0, "failed": 1, "blocked": 1, "restore_conflict": 1, "not_restored": 1,
    "unchanged": 2, "inconclusive": 2, "cancelled": 130,
}


class TrialError(ValueError):
    """A trial that was refused before anything on the phone changed."""

    failure_id = "app.trial_options_invalid"


@dataclass(frozen=True)
class Phone:
    """The one phone, build and user a trial is bound to."""

    adb: Path
    serial: str
    identity: DeviceIdentity


@dataclass(frozen=True)
class Factor:
    """One named thing a trial may change: a Developer Options profile with an exact restore."""

    name: str
    profile: str
    label: str

    def read(self, phone: Phone) -> list[dict[str, Any]]:
        """The original and the trial value of each setting. Changes nothing."""
        steps = prof.select_steps(prof.PROFILE_BY_NAME[self.profile], None, (), None)
        return dev_options._plan_entries(steps, phone.adb, phone.serial, phone.identity, None, None)

    def write(self, phone: Phone, snapshot: Path) -> None:
        """Save the originals to `snapshot`, then write the trial values and read them back."""
        dev_options.apply_profile(self.profile, phone.serial, snapshot, adb_path=phone.adb, locked_for=phone.identity)

    def verify(self, phone: Phone, settings: list[dict[str, Any]]) -> bool | None:
        """Whether the phone still holds the trial values; None when it could not be read."""
        for entry in settings:
            handler = dev_options._handler_for(
                phone.adb, phone.serial, phone.identity.android_user, entry["kind"], entry["name"], None)
            observed = handler.read()
            if observed["status"] not in {"observed", "missing"}:
                return None
            if not handler.matches_applied(observed, entry["applied_value"]):
                return False
        return True

    def restore(self, phone: Phone, snapshot: Path) -> dict[str, Any]:
        """Put the originals back and read them back; a value someone else set is left alone.

        A write that was cut off before it was recorded counts as ours only when the phone holds
        exactly the trial value (`accept_uncertain`).
        """
        return dev_options.restore_snapshot(
            phone.serial, snapshot, adb_path=phone.adb, accept_uncertain=True, locked_for=phone.identity)


FACTORS: dict[str, Factor] = {item.name: item for item in (
    Factor("touches", "touches", "Show touches on"),
    Factor("animations-off", "fast-ui", "animations off"),
)}


class _CtrlC:
    """Lets Ctrl+C stop a run, and holds it back while a setting is written or restored."""

    def __init__(self) -> None:
        self.count = 0
        self._held = True
        self._previous: Any = None
        self._installed = False

    def __enter__(self) -> Self:
        if threading.current_thread() is threading.main_thread():
            self._previous = signal.signal(signal.SIGINT, self._pressed)
            self._installed = True
        return self

    def __exit__(self, *_: object) -> None:
        if self._installed:
            signal.signal(signal.SIGINT, self._previous or signal.default_int_handler)

    def _pressed(self, *_: object) -> None:
        self.count += 1
        if not self._held:
            self._held = True  # a second press must not interrupt the restore that follows
            raise KeyboardInterrupt

    def stoppable(self, run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        if self.count:
            raise KeyboardInterrupt
        try:
            self._held = False
            return run()
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, the phone must still be restored
            return {"status": "error", "reason": f"The run stopped on an unexpected error ({type(exc).__name__})."}
        finally:
            self._held = True


@contextmanager
def reserve(identity: DeviceIdentity) -> Iterator[None]:
    """Keep the phone for one trial: ADAPT's settings lock, and the lease AI sessions check before they act."""
    from adapt_adb.mcp import (
        leases,  # importing the MCP package would slow the start of every command
    )

    with dev_options._device_lock(identity):
        manager = leases.LeaseManager() if leases.leases_enabled() else None
        if manager is not None:
            manager.set_client("adapt rapid run")
            try:
                holder = manager.acquire(identity.ro_serialno, call_s=LEASE_SECONDS)
            except (OSError, leases.LeaseLockTimeout):
                holder = manager = None  # an unusable lease folder does not block acting, as in the MCP server
            if holder is not None:
                raise tagged(TrialError(
                    f"Another AI session ({holder.client}) is using this phone. Nothing was changed. "
                    f"Its hold ends in about {holder.expires_in_s} s unless it acts again."), "device.busy")
        try:
            yield
        finally:
            if manager is not None:
                manager.release(identity.ro_serialno)


def check_snapshot_path(path: Path) -> None:
    """Refuse a snapshot path that is taken or cannot be written, before the phone is used."""
    if os.path.lexists(path):
        raise tagged(TrialError("The snapshot file already exists. Choose a new name; ADAPT never overwrites one."),
                     "devopts.snapshot_exists")
    probe = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        probe.unlink()
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or "the path is not valid"
        raise tagged(TrialError(f"The snapshot file cannot be written there: {reason}. Use an existing folder you own."),
                     "devopts.snapshot_io") from exc


def pending_changes(identity: DeviceIdentity, folder: Path) -> list[Path]:
    """Snapshots of this phone that were never restored: ADAPT's own, and those in `folder`.

    A snapshot the user saved in another folder cannot be found.
    """
    from adapt_adb.mcp import agent_tools

    own = agent_tools.state_dir() / agent_tools._identity_key(identity)
    found = [entry["path"] for entry in agent_tools.list_pending_snapshots(own)]
    for path in islice(folder.glob("*.json"), MAX_FOLDER_FILES):
        try:
            document = dev_options._load_snapshot(path)
        except (DevOptionsError, RecursionError):
            continue  # some other JSON file
        if document["status"] != "restored" and document["device"] == asdict(identity):
            found.append(path)
    return found


def recovery_command(serial: str, snapshot: Path) -> str:
    """The exact command that puts the phone back. The flag covers a write that was cut off."""
    return subprocess.list2cmdline(
        ["adapt", "dev-options", "restore", "-s", serial, "--snapshot", str(snapshot), "--accept-uncertain"])


def _text(exc: BaseException) -> str:
    return clean_device_text(str(exc), MAX_REASON_CHARS)


def _restore(factor: Factor, phone: Phone, snapshot: Path, ctrl_c: _CtrlC) -> dict[str, Any]:
    if not snapshot.exists():
        return {"status": "not_needed", "reason": "Nothing was written to the phone."}
    failure: BaseException = KeyboardInterrupt()
    for _ in range(RESTORE_ATTEMPTS):
        pressed = ctrl_c.count
        try:
            result = factor.restore(phone, snapshot)
        except KeyboardInterrupt:
            continue
        except Exception as exc:  # noqa: BLE001 - every failure must end in a report that names the recovery
            failure = exc
            if ctrl_c.count > pressed:
                continue  # Ctrl+C in a terminal also stops the phone command that was running
            break
        if result["ok"]:
            return {"status": "restored"}
        return {
            "status": "conflict",
            "reason": "A setting no longer holds the value ADAPT wrote, so ADAPT left it alone.",
            "conflicts": [clean_device_text(item, MAX_REASON_CHARS) for item in result["conflicts"]],
            "recovery_command": recovery_command(phone.serial, snapshot),
        }
    return {
        "status": "not_restored",
        "reason": _text(failure) or "The restore was interrupted.",
        "other_phone": isinstance(failure, DevOptionsError) and failure.kind == "identity_mismatch",
        "recovery_command": recovery_command(phone.serial, snapshot),
    }


def differences(baseline: dict[str, Any], trial: dict[str, Any]) -> list[dict[str, Any]]:
    """What the two runs did differently. The baseline is known to have passed."""
    found: list[dict[str, Any]] = []
    if trial["status"] not in {"passed", "crashed"}:
        step = (trial.get("failed_step") or {}).get("step")
        found.append({"what": "flow", "baseline": "passed", "trial": trial["status"], "step": step, "reason": trial.get("reason")})
    before, after = baseline.get("duration_ms"), trial.get("duration_ms")
    if trial["status"] == "passed" and before and after and max(before, after) >= 2 * min(before, after) and abs(before - after) >= SLOWER_MS:
        found.append({"what": "duration_ms", "baseline": before, "trial": after})
    crash = trial.get("crash") or {}
    if crash.get("kind") not in {None, "none_found", "unknown"}:
        found.append({"what": "crash", "baseline": (baseline.get("crash") or {}).get("kind", "unknown"), "trial": crash["kind"]})
    return found


def run_trial(
    factor: Factor,
    phone: Phone,
    snapshot: Path,
    run: Callable[[], dict[str, Any]],
    still_same: Callable[[], str | None],
) -> dict[str, Any]:
    """Run, change one factor, run again and restore. Call it inside `reserve`.

    `still_same` returns None, or a sentence saying how the phone or app is no longer the one the
    trial started with. Raises `DevOptionsError` only when the originals cannot be read at the start.
    """
    settings = factor.read(phone)
    report: dict[str, Any] = {
        "status": "", "exit_code": 0, "reason": "", "failure_id": None, "trial_name": factor.name,
        "settings": [{
            "name": entry["name"],
            "original": entry["original"]["value"],
            "original_was_set": entry["original"]["present"],
            "trial_value": entry["applied_value"],
            "differs": entry["changed"],
        } for entry in settings],
        "baseline": None, "trial": None, "differences": [], "gaps": [],
        "restore": {"status": "not_needed", "reason": "Nothing was written to the phone."},
    }

    def done(status: str, reason: str, failure_id: str | None = None) -> dict[str, Any]:
        report.update(status=status, reason=reason, failure_id=failure_id, exit_code=EXIT_CODES[status])
        return report

    if not any(entry["changed"] for entry in settings):
        return done("unchanged", "The phone already has the trial value, so there is nothing to compare. The flow was not run.")

    untouched = "No setting was changed."
    with _CtrlC() as ctrl_c:
        try:
            first = report["baseline"] = ctrl_c.stoppable(run)
        except KeyboardInterrupt:
            return done("cancelled", f"You stopped the first run. {untouched}")
        if first["status"] != "passed":
            return done("blocked", f"The first run did not pass, so there was no trial. {untouched}", "app.trial_blocked")
        moved = still_same()
        try:
            if moved is None and factor.read(phone) != settings:
                moved = "Something else changed the setting during the first run."
        except DevOptionsError as exc:
            return done("blocked", f"{_text(exc)} {untouched}", classify(exc, area="dev_options"))
        if moved is not None:
            return done("blocked", f"{moved} {untouched}", "app.trial_blocked")
        if ctrl_c.count:
            return done("cancelled", f"You stopped the run. {untouched}")

        problem: Exception | None = None
        held: bool | None = None
        cancelled = False
        try:
            factor.write(phone, snapshot)
            report["trial"] = ctrl_c.stoppable(run)
            held = factor.verify(phone, settings)
        except KeyboardInterrupt:
            cancelled = True
        except Exception as exc:  # noqa: BLE001 - the restore below must run whatever happened
            problem = exc
        if isinstance(problem, DevOptionsError) and problem.kind == "snapshot_exists":
            # Another program created that file after the check at the start. It is not this run's.
            return done("blocked", f"{_text(problem)} {untouched}", "devopts.snapshot_exists")
        restore = report["restore"] = _restore(factor, phone, snapshot, ctrl_c)

        second = report["trial"]
        if second is not None:
            report["differences"] = differences(first, second)
        if restore["status"] == "conflict":
            return done("restore_conflict", restore["reason"], "devopts.restore_conflict")
        if restore["status"] == "not_restored":
            other = restore.pop("other_phone")
            return done("not_restored", f"The original value was not confirmed on the phone. {restore['reason']}",
                        "devopts.identity_mismatch" if other else "app.trial_not_restored")
        back = untouched if restore["status"] == "not_needed" else "The original value is back on the phone."
        if cancelled or ctrl_c.count:
            return done("cancelled", f"You stopped the run. {back}")
        if problem is not None or second is None:
            return done("blocked", f"The change could not be made. {_text(problem) if problem else ''} {back}",
                        classify(problem, area="dev_options") if problem else "app.trial_blocked")

        gaps = report["gaps"]
        if held is None:
            gaps.append("ADAPT could not check that the setting stayed in place during the second run.")
        elif not held:
            gaps.append("Something else changed the setting during the second run.")
        moved = still_same()
        if moved is not None:
            gaps.append(moved)
        if "unknown" in {(outcome.get("crash") or {}).get("kind") for outcome in (first, second)}:
            gaps.append("ADAPT could not read whether your app crashed.")
        if second["status"] != "passed":
            return done("failed", "The first run passed and the second one did not.", "app.trial_failed")
        if gaps:
            return done("inconclusive", "Both runs passed, but the check has a gap.", "app.trial_inconclusive")
        return done("passed", "Both runs passed.")
