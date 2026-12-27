"""`adapt app compat`: which Android behavior changes wait for an app, and does it survive one of them?

Android lists its compatibility changes with the target version that turns each one on. The list is
only read. Trying one change turns it on for one test build between two runs of a flow: the order, the
snapshot and the restore are `trial_run.run_trial`, and the parsing is in `dev_entries`.

The rules follow AOSP's CompatChange.isEnabled and OverrideValidatorImpl. The only original ADAPT
accepts is "no override", so taking the override away is always the exact way back.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer

from adapt_adb import dev_entries as ent
from adapt_adb import dev_options, rapid, screen_lock, trial_run
from adapt_adb import development as dev
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import validate_target
from adapt_adb.doctor import UnsafeAdbServerError
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    tagged,
)
from adapt_adb.progress import operation
from adapt_adb.trial_run import EXIT_CODES, Factor, Phone

PREVIEW_SDK = 10_000  # the target version of an app built for an unfinished Android
OPENERS = {"app_launch", "app_open_link"}
NOT_ON_SCREEN = {"app_stop", "app_state", "log_mark"}
LIST_NOTE = ("This is the phone's own list. Other phones and Android versions have other changes, and Android documents more behavior "
             "changes than this list has. A change matters only if your app uses what it changes.")
TRY_NOTE = ("One change alone is not the same as raising the target version: some changes only work together, and some are checked only "
            "when an app is built or installed. Android reported the change as on, which does not prove that your app reached the changed "
            "code. Each run was done once, so chance or something left over from the first run can also explain a difference.")
KILL_NOTE = "Android closes your app each time a change is turned on or off. ADAPT does not count that as a crash."


class CompatOptionsError(ValueError):
    """Options that were refused before the phone was used."""

    failure_id = "app.compat_options_invalid"


class CompatError(dev_options.DevOptionsError):
    """This app or this change cannot be used. Raised before anything is written."""

    failure_id = "app.compat_refused"

    def __init__(self, message: str) -> None:
        super().__init__("unsupported_state", message)


def _unknown(message: str) -> CompatError:
    return tagged(CompatError(message), "app.compat_unknown")


# -- what the phone says ----------------------------------------------------


@dataclass(frozen=True)
class AppFacts:
    """What decides which changes the app gets. None: the phone did not say."""

    version: int | None
    target: int | None
    debuggable: bool | None
    system: bool | None
    users: int | None  # for how many of the phone's users it is installed


@dataclass(frozen=True)
class Facts:
    app: AppFacts
    platform: int  # the highest target version this phone's Android takes into account
    listed: ent.CompatList


def parse_app(text: str, package: str) -> AppFacts:
    fields = ent.package_fields(text, package) or []
    known = dev.parse_package_dump(text, package)
    versions = [line for line in fields if line.startswith("versionCode=")]
    targets = [part.removeprefix("targetSdk=") for line in versions for part in line.split() if part.startswith("targetSdk=")]
    target = int(targets[0]) if len(targets) == 1 and targets[0].isdecimal() and len(targets[0]) <= 5 else None
    flags = [line.partition("=[")[2].rstrip("] ").split() for line in fields if line.startswith(("flags=[", "pkgFlags=["))]
    system = any({"SYSTEM", "UPDATED_SYSTEM_APP"} & set(item) for item in flags) if flags else None
    return AppFacts(known["version_code"], target, known["debuggable"], system, ent.installed_users(text, package))


def _ask(phone: Phone, args: list[str], what: str) -> str:
    """One answer. A failed command never quotes it, because these answers name other apps."""
    try:
        text = dev_options._run_checked(phone.adb, phone.serial, ["shell", *args])
    except dev_options.AdbCommandError as exc:
        raise _unknown(f"The phone did not give {what}.") from exc
    return text.replace("\r\n", "\n")


def read_facts(phone: Phone, package: str) -> Facts:
    app = parse_app(_ask(phone, ["dumpsys", "package", package], "the facts about your app"), package)
    if app.target is None:
        raise _unknown("The phone did not say which Android version your app targets.")
    sdk = _ask(phone, ["getprop", "ro.build.version.sdk"], "its Android version").strip()
    codename = _ask(phone, ["getprop", "ro.build.version.codename"], "its Android version").strip()
    if not (sdk.isdecimal() and len(sdk) <= 3 and codename):
        raise _unknown("The phone did not give its Android version.")
    listed = ent.parse_compat_changes(_ask(phone, ["dumpsys", "platform_compat"], "its list of compatibility changes"), package)
    if not listed.complete or not listed.changes:
        raise _unknown("The phone's list of compatibility changes could not be read completely.")
    return Facts(app, int(sdk) if codename == "REL" else PREVIEW_SDK, listed)


# -- which changes are waiting ----------------------------------------------


def place(change: ent.CompatChange, app_target: int, platform: int, target: int) -> str:
    """Where one change stands for an app that would go from `app_target` to `target`."""
    if not change.understood:
        return "unknown"
    if change.state != "none":
        return "overridden"
    if change.logging_only:
        return "logging_only"
    if change.disabled:
        return "off_for_every_app"
    if change.flag_off:
        return "held_back_by_android"
    if change.since is None or change.since <= min(app_target, platform):
        return "on"
    if change.since > target:
        return "later_target"
    return "turns_on" if change.since <= platform else "needs_newer_android"


def _row(change: ent.CompatChange) -> dict[str, Any]:
    return {"id": change.id, "name": change.name, "on_from_target": change.since}


def _override(change: ent.CompatChange) -> dict[str, Any]:
    in_effect = {"true": "on", "false": "off"}.get(change.evaluated or "", "none")
    return {**_row(change), "in_effect": in_effect, "limited_to_versions": bool(change.raw and change.raw.startswith("["))}


@operation("Reading the phone's compatibility changes")
def compat_list(serial: str, package: str, target: int | None = None) -> dict[str, Any]:
    """The changes that would turn on for the app at `target`. Changes nothing."""
    validate_target(serial)
    dev.validate_package(package)
    if target is not None and not 1 <= target <= PREVIEW_SDK:
        raise CompatOptionsError(f"--target must be an API level from 1 to {PREVIEW_SDK}.")
    adb = dev_options._resolve_adb_path(None)
    phone = Phone(adb, serial, dev_options._read_identity(adb, serial))
    rapid._read_app(serial, package, phone.identity.android_user)
    facts = read_facts(phone, package)
    now = facts.app.target
    assert now is not None
    goal = now + 1 if target is None else target
    if not now < goal <= PREVIEW_SDK:
        raise CompatOptionsError(f"Your app already targets {now}. Give a higher --target.")
    changes = sorted(facts.listed.changes.values(), key=lambda item: (item.since or 0, item.id))
    places = {item.id: place(item, now, facts.platform, goal) for item in changes}
    counts = Counter(places.values())
    counts["unknown"] += facts.listed.unreadable
    names = ("turns_on", "on", "later_target", "needs_newer_android", "off_for_every_app", "held_back_by_android", "logging_only",
             "overridden", "unknown")
    return {
        "schema_version": 1, "status": "observed", "exit_code": 0, "serial": serial, "package": package,
        "version_code": facts.app.version, "debuggable": facts.app.debuggable, "system_app": facts.app.system,
        "target_sdk": now, "compared_target": goal, "phone_sdk": facts.platform,
        "installed_for_users": facts.app.users,
        "turns_on": [_row(item) for item in changes if places[item.id] == "turns_on"],
        "overrides": [_override(item) for item in changes if item.state != "none"],
        "counts": {name: counts[name] for name in names}, "mutations": [], "note": LIST_NOTE,
    }


# -- trying one change ------------------------------------------------------


def eligible(facts: Facts, number: int) -> ent.CompatChange:
    """The change, when it can be tried on this app and taken back exactly. Raises otherwise."""
    app = facts.app
    if app.system is None or app.debuggable is None or app.target is None:
        raise _unknown("The phone did not say whether your app is a test build that ADAPT may use.")
    if app.system:
        raise CompatError("This app is part of the phone's system. ADAPT tries a change only on a test build you installed.")
    if not app.debuggable:
        raise CompatError("This is a release build. Android lets a change be turned on only for a debuggable build.")
    change = facts.listed.changes.get(number)
    if change is None:
        if facts.listed.unreadable:
            raise _unknown(f"The phone's list has no readable entry for change {number}.")
        raise CompatError(f"This phone has no compatibility change with the number {number}.")
    if not change.understood:
        raise _unknown(f"The phone describes change {number} in a way ADAPT does not know.")
    if change.state != "none":
        raise CompatError(f"Your app already has an override for change {number}, so ADAPT leaves it alone.")
    where = place(change, app.target, facts.platform, PREVIEW_SDK)
    reason = {
        "logging_only": "is only written to the log and cannot be turned on",
        "held_back_by_android": "is held back by Android itself on this phone",
        "on": "is already on for your app",
        "needs_newer_android": "belongs to a newer Android version than this phone has",
    }.get(where)
    if reason:
        raise CompatError(f"Change {number} {reason}.")
    return change


@dataclass(frozen=True)
class ChangeFactor(Factor):
    """One compatibility change of one app, as the one thing a trial may change."""

    package: str = ""
    change: int = 0
    seen: dict[str, Any] = field(default_factory=dict, compare=False)  # what the report needs from the trial

    def read(self, phone: Phone) -> list[dict[str, Any]]:
        """Checks everything again each time: `run_trial` calls it at the start and just before the write."""
        facts = read_facts(phone, self.package)
        self.seen.update(facts=facts, change=eligible(facts, self.change))
        return [{"name": str(self.change), "original": {"present": True, "value": "none"}, "applied_value": "on", "changed": True}]

    def write(self, phone: Phone, snapshot: Path) -> None:
        try:
            dev_options.write_trial_value(self.profile, "on", phone.serial, snapshot, first=True, adb_path=phone.adb,
                                          locked_for=phone.identity, package=self.package, change=self.change)
        except dev_options.DevOptionsError as exc:
            if exc.kind == "readback_failed":
                raise tagged(CompatError("Android accepted the change but did not report it as on."), "app.compat_blocked") from exc
            if exc.kind in {"adb_error", "denied"}:
                raise tagged(CompatError(f"Android refused it: {clean_device_text(str(exc), 200)}"), "app.compat_blocked") from exc
            raise

    def _is_on(self, phone: Phone) -> bool | None:
        """Whether Android reports the change as on for the app; None when the phone does not say."""
        return dev_options.trial_value_holds(self.profile, "on", phone.serial, phone.identity, adb_path=phone.adb,
                                             package=self.package, change=self.change)

    def verify(self, phone: Phone, settings: list[dict[str, Any]]) -> bool | None:
        held = self.seen["held"] = self._is_on(phone)
        return held

    def restore(self, phone: Phone, snapshot: Path) -> dict[str, Any]:
        result = super().restore(phone, snapshot)
        if not result["ok"] and self._is_on(phone) is None:
            raise tagged(CompatError("The phone did not say whether the change is still on."), "app.compat_not_restored")
        self.seen["app_installed"] = result.get("app_installed")
        return result


def _checked(serial: str, package: str, change: str, flow: Path, snapshot: Path) -> tuple[ChangeFactor, str, list[dict[str, Any]], Path]:
    """Everything that can be checked without the phone."""
    if not (change.isascii() and change.isdecimal() and not change.startswith("0") and int(change[:20]) <= ent.MAX_CHANGE_ID):
        raise CompatOptionsError("--change must be the number of one change, such as 135634846. Names are not accepted.")
    factor = ChangeFactor("compat", "trial-compat-change", f"change {change} on", package, int(change))
    _, name, steps, snapshot = rapid._checked(serial, package, flow, factor.name, snapshot, {factor.name: factor})
    first = next((step["tool"] for step in steps if step["tool"] not in NOT_ON_SCREEN), None)
    if first not in OPENERS:
        raise CompatOptionsError("Android closes your app when a change is turned on, so the flow must open it first. "
                                 "Start the flow with app_stop and app_launch.")
    return factor, name, steps, snapshot


def compat_preview(serial: str, package: str, change: str, flow: Path, snapshot: Path) -> dict[str, Any]:
    """What `--yes` would do. Never contacts the phone."""
    factor, name, steps, snapshot = _checked(serial, package, change, flow, snapshot)
    return {"schema_version": 1, "status": "preview", "exit_code": 0, "serial": serial, "package": package, "flow": name,
            "change": {"id": factor.change}, "snapshot": str(snapshot), "device_access": False,
            "steps": [step.get("label") or step["tool"] for step in steps],
            "users_note": "If your app is installed for several users of the phone, the change applies to all of them until it is removed.",
            "note": "Nothing was run and the phone was not contacted. Add --yes to run it."}


@operation("Running the flow with and without the change")
def compat_run(serial: str, package: str, change: str, flow: Path, snapshot: Path) -> dict[str, Any]:
    """Run a flow, turn one change on for the app, run it again and take the change back.

    Raises before any change when the phone, app, change, flow or snapshot path is not usable.
    """
    factor, name, steps, snapshot = _checked(serial, package, change, flow, snapshot)
    report = rapid.run_factor(factor, name, snapshot, serial, package, lambda phone: rapid._run_once(phone.adb, serial, package, steps))
    seen = factor.seen
    outcomes = [item for item in (report["baseline"], report["trial"]) if item is not None]
    if seen.get("app_installed") is False:
        report["gaps"].append("Your app is no longer installed.")
    # A failed step stays a failure without crash records. Every other gap means the runs may have differed in more than the change.
    unreadable_crash = any(trial_run._crash_unknown(item) for item in outcomes)
    if report["status"] == "failed" and len(report["gaps"]) > (1 if unreadable_crash else 0):
        report.update(status="inconclusive", exit_code=EXIT_CODES["inconclusive"], failure_id="app.trial_inconclusive",
                      reason="The second run did not pass, but ADAPT could not confirm that this change was the only difference.")
    report["failure_id"] = report["failure_id"] and report["failure_id"].replace("app.trial_", "app.compat_")
    for key in ("settings", "trial_name", "trial_label"):
        del report[key]
    app = seen["facts"].app
    was_on = report["trial"] is not None or (report["snapshot"] is not None and report["status"] != "blocked")
    return {**report, "change": _row(seen["change"]), "change_confirmed": seen.get("held") is True, "target_sdk": app.target,
            "installed_for_users": app.users, "users_note": _users_note(app.users, report["restore"]["status"] == "restored") if was_on else None, "note": TRY_NOTE}


def _users_note(users: int | None, removed: bool) -> str | None:
    if users is None:
        return "The change applied to your app for every user of the phone who has it. How many that are is unknown."
    if users > 1:
        end = " until it was removed." if removed else ", and may still be on there."
        return f"Your app is installed for {users} users of the phone. The change also applied to it in the others{end}"
    return None


# -- the command ------------------------------------------------------------


def _named(change: dict[str, Any]) -> str:
    since = change["on_from_target"]
    return f"{change['id']} {change['name'] or '(no name)'}" + (f", on from target {since}" if since else "")


def _render_list(report: dict[str, Any]) -> str:
    counts, goal = report["counts"], report["compared_target"]
    build = {True: "test build", False: "release build", None: "build type unknown"}[report["debuggable"]]
    lines = ["ADAPT / APP COMPAT", f"App: {report['package']}, version code {report['version_code']}, {build}, targets {report['target_sdk']}",
             f"Turn on when your app targets {goal}: {counts['turns_on']}"]
    lines += [f"  {_named(item)}" for item in report["turns_on"]]
    lines.append(f"Overrides already set for your app: {len(report['overrides'])}")
    for item in report["overrides"]:
        effect = {"on": "turned on", "off": "turned off", "none": "not in effect now"}[item["in_effect"]]
        lines.append(f"  {_named(item)}: {effect}" + (", only for some versions of your app" if item["limited_to_versions"] else ""))
    lines.append(f"Other changes: {counts['on']} already on, {counts['later_target']} for a later target, "
                 f"{counts['off_for_every_app']} off for every app, {counts['held_back_by_android']} held back by Android, "
                 f"{counts['logging_only']} only logged, {counts['unknown']} unknown")
    if counts["needs_newer_android"]:
        lines.append(f"{counts['needs_newer_android']} more belong to target {goal} but need a newer Android than this phone has.")
    if report["turns_on"] and report["debuggable"] and not report["system_app"]:
        lines.append("To try one, add --change with its number, --flow and --snapshot.")
    elif report["debuggable"] is False:
        lines.append("Changes can be tried only on a debuggable build of your app.")
    return "\n".join([*lines, report["note"]])


def _render_preview(report: dict[str, Any]) -> str:
    return "\n".join([
        "ADAPT / APP COMPAT / PREVIEW", f"App: {report['package']}", f"Flow: {report['flow']}",
        "1. Check that this is a test build and that the change is off, without an override",
        "2. Run the flow: " + ", ".join(report["steps"]),
        f"3. Save the original state to {report['snapshot']}",
        f"4. Turn on change {report['change']['id']} for this app only, and run the flow again",
        "5. Remove the override and check that it is gone",
        KILL_NOTE, report["users_note"], report["note"]])


def _outcome(report: dict[str, Any]) -> str:
    trial = report["trial"]
    if trial is None:
        return "second run not finished" if report["status"] == "cancelled" and report["snapshot"] else "not tried"
    text = "your app crashed or froze" if trial["status"] == "crashed" else trial["status"].replace("_", " ")
    step = trial.get("failed_step")
    if step:
        text += f" at step {step['step']} ({step['label'] or step['tool']})"
    if trial.get("phone_state"):
        text += f", {screen_lock.SHORT[trial['phone_state']]}"
    for item in report["differences"]:
        if item["what"] == "duration_ms":
            how = "slower" if item["trial"] > item["baseline"] else "faster"
            text += f", much {how} ({item['baseline'] / 1000:.1f} s -> {item['trial'] / 1000:.1f} s)"
        elif item["what"] == "crash" and trial["status"] != "crashed":
            text += ", and your app crashed or froze"
    return text


def _render_run(report: dict[str, Any]) -> str:
    restore = report["restore"]
    after = {"restored": "Override removed again.", "not_needed": "Nothing was changed.",
             "conflict": "The override is no longer the one ADAPT set, so ADAPT left it alone.",
             "not_restored": "ADAPT could not confirm that the override is gone."}[restore["status"]]
    lines = ["ADAPT / APP COMPAT",
             f"App: {report['package']}, version code {report['version_code']}, targets {report['target_sdk']}", f"Flow: {report['flow']}",
             f"Change: {_named(report['change'])}",
             f"As it is now: {rapid._describe_run(report['baseline'], report['status'])}",
             f"Change {report['change']['id']} on for your app: {_outcome(report)}. {after}"]
    lines += [f"  {item}" for item in restore.get("conflicts", [])]
    lines += [f"Gap: {item}" for item in report["gaps"]]
    lines.append(f"Result: {report['status'].replace('_', ' ')}. {report['reason']}")
    if restore.get("recovery_command"):
        lines.append("To remove the override, run: " + restore["recovery_command"])
    if report["users_note"]:
        lines.append(report["users_note"])
    if report["trial"] is not None:
        lines.append(report["note"])
    return "\n".join(lines)


def _report(serial: str, package: str, target: int | None, change: str | None, flow: Path | None, snapshot: Path | None,
            yes: bool) -> dict[str, Any]:
    if change is None and flow is None and snapshot is None:
        if yes:
            raise CompatOptionsError("--yes goes with --change, --flow and --snapshot. The list alone changes nothing.")
        return compat_list(serial, package, target)
    if change is None or flow is None or snapshot is None:
        raise CompatOptionsError("To try a change, give --change, --flow and --snapshot together.")
    if target is not None:
        raise CompatOptionsError("--target is for the list. It does not go with --change.")
    return (compat_run if yes else compat_preview)(serial, package, change, flow, snapshot)


@dev.app_app.command("compat")
def compat_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact ADB target from `adapt devices`."),
    package: str = typer.Option(..., "--package", help="Your app's exact application ID."),
    target: int | None = typer.Option(None, "--target", help="Target version to compare with. Without it, the one after your app's own."),
    change: str | None = typer.Option(None, "--change", help="Number of one change to try, from the list."),
    flow: Path | None = typer.Option(None, "--flow", help="With --change: the flow file to run without and with the change."),
    snapshot: Path | None = typer.Option(None, "--snapshot", help="With --change: new file that keeps the original state for recovery."),
    yes: bool = typer.Option(False, "--yes", "-y", help="With --change: run it on the phone. Without it, only preview."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report on stdout."),
) -> None:
    """Show which Android changes reach your app at its next target version, or try one on a test build."""
    try:
        report = _report(serial, package, target, change, flow, snapshot, yes)
        failure_id = report.pop("failure_id", None)
    except (ValueError, dev_options.DevOptionsError, UnsafeAdbServerError) as exc:
        failure_id = classify(exc, area="dev_options")
        if failure_id == "app.trial_options_invalid":  # raised by the shared flow checks
            failure_id = "app.compat_options_invalid"
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc), 2000)}
    context = FailureContext.from_runtime(command="app compat")
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        if report["status"] == "refused":
            typer.echo(f"Error: {report['error']}", err=True)
        else:
            render = _render_list if change is None else _render_run if yes else _render_preview
            typer.echo(render(report))
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
