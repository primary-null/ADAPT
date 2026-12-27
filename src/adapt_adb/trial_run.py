"""Run one journey, change one setting, run it again, and always put the setting back.

`run_trial` changes the setting once, `run_values` tries several values of it in turn. Both use one
order: run, save the original, change and run again for each value, restore once. The save, the
change, the readback and the restore are the `dev-options` transaction, so its snapshot is also
the recovery file and `adapt dev-options restore` is the recovery command. What a run does is the
caller's: it is only a callable that returns an outcome.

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
from collections.abc import Callable, Iterator, Sequence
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
from adapt_adb.screen_lock import SHORT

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


@dataclass(frozen=True)
class Axis:
    """One setting a trial may give several values: a profile of `TRIAL_PROFILES`."""

    name: str
    profile: str
    label: str

    def read(self, phone: Phone) -> dict[str, Any]:
        """The original: `present`, `value` and `extras`. Changes nothing."""
        return dev_options.read_trial(self.profile, phone.serial, phone.identity, adb_path=phone.adb)

    def write(self, phone: Phone, snapshot: Path, value: str, *, first: bool) -> None:
        """Write one value and read it back. The first write saves the original to `snapshot`."""
        dev_options.write_trial_value(self.profile, value, phone.serial, snapshot, first=first,
                                      adb_path=phone.adb, locked_for=phone.identity)

    def holds(self, phone: Phone, value: str) -> bool | None:
        """Whether the phone still holds that value; None when it could not be read."""
        return dev_options.trial_value_holds(self.profile, value, phone.serial, phone.identity, adb_path=phone.adb)

    def restore(self, phone: Phone, snapshot: Path) -> dict[str, Any]:
        """As `Factor.restore`."""
        return dev_options.restore_snapshot(
            phone.serial, snapshot, adb_path=phone.adb, accept_uncertain=True, locked_for=phone.identity)


@dataclass(frozen=True)
class Value:
    """One value to try: what the person asked for, and what is written for it."""

    text: str
    written: str
    is_original: bool = False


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
def reserve(identity: DeviceIdentity, *, client: str = "adapt rapid run", seconds: int = LEASE_SECONDS) -> Iterator[None]:
    """Keep the phone for one trial: ADAPT's settings lock, and the lease AI sessions check before they act."""
    from adapt_adb.mcp import (
        leases,  # importing the MCP package would slow the start of every command
    )

    with dev_options._device_lock(identity):
        manager = leases.LeaseManager() if leases.leases_enabled() else None
        if manager is not None:
            manager.set_client(client)
            try:
                holder = manager.acquire(identity.ro_serialno, call_s=seconds)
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


def _restore(factor: Factor | Axis, phone: Phone, snapshot: Path, ctrl_c: _CtrlC) -> dict[str, Any]:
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
    if not any(entry["changed"] for entry in settings):
        return _done(report, "unchanged", "The phone already has the trial value, so there is nothing to compare. The flow was not run.")

    change = _Change(lambda: factor.write(phone, snapshot), run, lambda: factor.verify(phone, settings))

    def judge(moved: str | None) -> None:
        gaps = report["gaps"]
        if change.held is None:
            gaps.append("ADAPT could not check that the setting stayed in place during the second run.")
        elif not change.held:
            gaps.append("Something else changed the setting during the second run.")
        if moved is not None:
            gaps.append(moved)
        if any(_crash_unknown(outcome) for outcome in (report["baseline"], change.outcome)):
            gaps.append("ADAPT could not read whether your app crashed.")
        locked = change.outcome.get("phone_state")
        if locked:
            gaps.append(f"When the second run stopped, {SHORT[locked]}.")
            _done(report, "inconclusive", "The second run did not count, because the phone was not ready for it.", "app.trial_inconclusive")
        elif change.outcome["status"] != "passed":
            _done(report, "failed", "The first run passed and the second one did not.", "app.trial_failed")
        elif gaps:
            _done(report, "inconclusive", "Both runs passed, but the check has a gap.", "app.trial_inconclusive")
        else:
            _done(report, "passed", "Both runs passed.")

    _run_changes(report, [change], run, still_same, judge, untouched=lambda: factor.read(phone) == settings,
                 restore=lambda ctrl_c: _restore(factor, phone, snapshot, ctrl_c))
    report["trial"] = change.outcome
    if change.outcome is not None and not change.outcome.get("phone_state"):
        report["differences"] = differences(report["baseline"], change.outcome)
    return report


def run_values(
    axis: Axis,
    phone: Phone,
    snapshot: Path,
    original: dict[str, Any],
    values: Sequence[Value],
    run: Callable[[Value | None], dict[str, Any]],
    still_same: Callable[[], str | None],
) -> dict[str, Any]:
    """Run at the original, then at each other value, and restore once. Call it inside `reserve`.

    `original` is what `axis.read` gave. `run` gets the value in place, or None for the original.
    An outcome may carry `gap`, a sentence about why it does not count. A value whose run fails does
    not stop the others; a setting ADAPT could not confirm, a changed phone and Ctrl+C do.
    """
    report: dict[str, Any] = {
        "status": "", "exit_code": 0, "reason": "", "failure_id": None, "axis": axis.name,
        "original": original["value"], "original_was_set": original["present"], "baseline": None, "values": [], "gaps": [],
        "restore": {"status": "not_needed", "reason": "Nothing was written to the phone."},
    }
    changes: list[_Change] = []
    rows: list[tuple[Value, _Change | None]] = []

    def change_to(value: Value, first: bool) -> _Change:
        return _Change(lambda: axis.write(phone, snapshot, value.written, first=first), lambda: run(value),
                       lambda: axis.holds(phone, value.written))

    for value in values:
        change = None
        if not value.is_original:
            change = change_to(value, first=not changes)
            changes.append(change)
        rows.append((value, change))

    def judge(moved: str | None) -> None:
        gaps = report["gaps"]
        for value, change in rows:
            if change is None or change.outcome is None:
                continue
            if change.held is None:
                gaps.append(f"ADAPT could not check that {axis.name} {value.text} stayed in place during its run.")
            elif not change.held:
                gaps.append(f"Something else changed the setting during the run at {axis.name} {value.text}.")
            if change.outcome.get("phone_state"):
                gaps.append(f"When the run at {axis.name} {value.text} stopped, {SHORT[change.outcome['phone_state']]}, so it does not count.")
            if change.outcome.get("gap"):
                gaps.append(change.outcome["gap"])
        if moved is not None:
            gaps.append(moved)
        ran = [change.outcome for change in changes if change.outcome is not None]
        if any(_crash_unknown(outcome) for outcome in (report["baseline"], *ran)):
            gaps.append("ADAPT could not read whether your app crashed.")
        locked = sum(bool(outcome.get("phone_state")) for outcome in ran)
        failed = sum(outcome["status"] != "passed" for outcome in ran) - locked
        if len(ran) < len(changes):
            gaps.append(f"{len(changes) - len(ran)} of {len(changes)} values were not run.")
        if failed:
            _done(report, "failed", f"The flow passed at your own value and did not pass at {failed} of {len(ran)} other "
                                    f"value{'' if len(ran) == 1 else 's'}.", "app.trial_failed")
        elif locked:
            _done(report, "inconclusive", "Not every run counted, because the phone was not ready for it.", "app.trial_inconclusive")
        elif gaps:
            _done(report, "inconclusive", "Every run passed, but the check has a gap.", "app.trial_inconclusive")
        else:
            _done(report, "passed", "The flow passed at every value.")

    if changes:
        _run_changes(report, changes, lambda: run(None), still_same, judge, untouched=lambda: axis.read(phone) == original,
                     restore=lambda ctrl_c: _restore(axis, phone, snapshot, ctrl_c))
    else:
        _done(report, "unchanged", "The phone already has every value you gave, so there is nothing to compare. The flow was not run.")
    report["values"] = [_value_row(value, change) for value, change in rows]
    return report


def _value_row(value: Value, change: _Change | None) -> dict[str, Any]:
    row: dict[str, Any] = {"value": value.text, "written": value.written}
    if change is None:
        return {**row, "status": "skipped", "reason": "This is the phone's own value, which the first run used."}
    if change.outcome is None:
        return {**row, "status": "not_finished" if change.started else "not_run"}
    return {**row, **change.outcome}


@dataclass
class _Change:
    """One change of the setting: write it, run, and check that it is still there."""

    write: Callable[[], None]
    run: Callable[[], dict[str, Any]]
    check: Callable[[], bool | None]
    started: bool = False
    outcome: dict[str, Any] | None = None
    held: bool | None = None


def _done(report: dict[str, Any], status: str, reason: str, failure_id: str | None = None) -> dict[str, Any]:
    report.update(status=status, reason=reason, failure_id=failure_id, exit_code=EXIT_CODES[status])
    return report


def _crash_unknown(outcome: dict[str, Any]) -> bool:
    return (outcome.get("crash") or {}).get("kind") == "unknown"


def _run_changes(
    report: dict[str, Any],
    changes: Sequence[_Change],
    run: Callable[[], dict[str, Any]],
    still_same: Callable[[], str | None],
    judge: Callable[[str | None], None],
    *,
    untouched: Callable[[], bool],
    restore: Callable[[_CtrlC], dict[str, Any]],
) -> None:
    """The one order every trial follows: run, make each change and run again, restore once.

    Fills `baseline`, `restore` and the verdict of `report`. `judge` gives the verdict when the
    original is back and nothing went wrong on the way; it gets what `still_same` last said.
    """
    unwritten = "No setting was changed."
    with _CtrlC() as ctrl_c:
        try:
            first = report["baseline"] = ctrl_c.stoppable(run)
        except KeyboardInterrupt:
            _done(report, "cancelled", f"You stopped the first run. {unwritten}")
            return
        if first["status"] != "passed":
            _done(report, "blocked", f"The first run did not pass, so there was no trial. {unwritten}", "app.trial_blocked")
            return
        moved = still_same()
        try:
            if moved is None and not untouched():
                moved = "Something else changed the setting during the first run."
        except DevOptionsError as exc:
            _done(report, "blocked", f"{_text(exc)} {unwritten}", classify(exc, area="dev_options"))
            return
        if moved is not None:
            _done(report, "blocked", f"{moved} {unwritten}", "app.trial_blocked")
            return
        if ctrl_c.count:
            _done(report, "cancelled", f"You stopped the run. {unwritten}")
            return

        problem: Exception | None = None
        cancelled = False
        try:
            for number, change in enumerate(changes):
                if number:
                    moved = still_same()
                    if moved is not None or ctrl_c.count:
                        break
                change.started = True
                change.write()
                change.outcome = ctrl_c.stoppable(change.run)
                change.held = change.check()
                if change.held is not True:
                    break  # the phone is gone, or the value is no longer ours to replace
        except KeyboardInterrupt:
            cancelled = True
        except Exception as exc:  # noqa: BLE001 - the restore below must run whatever happened
            problem = exc
        if isinstance(problem, DevOptionsError) and problem.kind == "snapshot_exists":
            # Another program created that file after the check at the start. It is not this run's.
            _done(report, "blocked", f"{_text(problem)} {unwritten}", "devopts.snapshot_exists")
            return
        restored = report["restore"] = restore(ctrl_c)

        if restored["status"] == "conflict":
            _done(report, "restore_conflict", restored["reason"], "devopts.restore_conflict")
            return
        if restored["status"] == "not_restored":
            other = restored.pop("other_phone")
            _done(report, "not_restored", f"The original value was not confirmed on the phone. {restored['reason']}",
                  "devopts.identity_mismatch" if other else "app.trial_not_restored")
            return
        back = unwritten if restored["status"] == "not_needed" else "The original value is back on the phone."
        if cancelled or ctrl_c.count:
            _done(report, "cancelled", f"You stopped the run. {back}")
        elif problem is not None:
            _done(report, "blocked", f"The change could not be made. {_text(problem)} {back}", classify(problem, area="dev_options"))
        else:
            judge(moved if moved is not None else still_same())
