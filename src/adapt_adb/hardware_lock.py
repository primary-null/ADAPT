"""`adapt detect attest`: ask the phone's secure hardware whether the bootloader is really locked.

`detect inspect` reads what Android says about itself, and a changed system can say anything. Here
the secure hardware signs the answer with a certificate that leads to one of Google's published
keys, and ADAPT checks that signature on your computer.

https://developer.android.com/privacy-and-security/security-key-attestation
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

import typer

from adapt_adb import cert_chain, helper_jar, safety
from adapt_adb import development as dev
from adapt_adb.adb import resolve_adb
from adapt_adb.app_evidence import _guard_and_run, clean_device_text
from adapt_adb.device_state import detect_app, validate_target
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    emit_failure,
    query_failure_id,
    tagged,
)
from adapt_adb.progress import operation

RESOURCE = Path(__file__).resolve().parent / "resources" / "attest"
ENTRY = "org.adaptadb.attest.AdaptAttest"
MIN_API = 29
REVOKED_URL = "https://android.googleapis.com/attestation/status"
MAX_REVOKED = 16 * 1024 * 1024
EXIT_CODES = {"locked": 0, "locked_own_key": 0, "unlocked": 1, "boot_failed": 1, "not_genuine": 1, "revoked": 1,
              "software_only": 2, "unknown_root": 2, "not_available": 2, "unknown": 2}
TRUSTED = {"locked", "locked_own_key", "unlocked", "boot_failed"}
SUMMARIES = {
    "locked": "The secure hardware confirms it: the bootloader is locked and the phone started its maker's system.",
    "locked_own_key": "The bootloader is locked, but the phone started a system signed with a key that the owner installed.",
    "unlocked": "The secure hardware says that the bootloader is unlocked.",
    "boot_failed": "The secure hardware says that the check of the system failed when the phone started.",
    "not_genuine": "The answer was changed on the phone or is not from its secure hardware, so nothing it says can be trusted.",
    "revoked": "Google has withdrawn a certificate in the answer, so it does not prove anything.",
    "software_only": "Only software signed the answer, not secure hardware, so it does not prove anything.",
    "unknown_root": "The answer is signed correctly, but it does not lead to a Google key that ADAPT knows.",
    "not_available": "This phone gave no answer from its secure hardware.",
    "unknown": "The secure hardware answered, but did not say whether the bootloader is locked.",
}
NOTE = ("This proves what the secure hardware signed, not that the phone was never changed. Root tools can forge an answer with a "
        "stolen key, and temporary root leaves a locked bootloader locked.")


def _command(bundle: helper_jar.HelperBundle, challenge: bytes) -> list[str]:
    args = ["shell", "-T", "app_process", f"-Djava.class.path={bundle.remote_path}", "/", ENTRY, "chain", challenge.hex()]
    if safety.match_agent_shell_shape(args) != "attest_read":
        raise tagged(dev.DevelopmentError("ADAPT refused an unexpected command."), "device.command_failed")
    return args


def parse_output(text: str) -> tuple[list[bytes], str | None]:
    """The certificates, or why there are none."""
    certificates: list[bytes] = []
    count, problem = None, "no_answer"
    for line in text.splitlines():
        if not line.strip().startswith("ADAPT_ATTEST "):
            continue
        kind, _, rest = line.strip().removeprefix("ADAPT_ATTEST ").partition(" ")
        if kind == "cert" and len(certificates) < cert_chain.MAX_CHAIN:
            try:
                certificates.append(base64.b64decode(rest, validate=True))
            except (binascii.Error, ValueError):
                return [], "unreadable"
        elif kind == "ok" and re.fullmatch(r"[0-9]{1,4}", rest):
            count = int(rest)
        elif kind == "error" and re.fullmatch(r"[A-Za-z0-9_$]{1,80}", rest):
            problem = rest
    return (certificates, None) if certificates and count == len(certificates) else ([], problem)


def judge(certificates: list[bytes], challenge: bytes, revoked: set[str] | None = None) -> dict[str, Any]:
    """What the chain proves. Every doubt ends in a status that is not `locked`."""
    try:
        chain = [cert_chain.parse_certificate(data) for data in certificates]
        if not chain or chain[0].attestation is None:
            return {"status": "not_genuine", "reason": "the first certificate has no attestation"}
        found = cert_chain.parse_attestation(chain[0].attestation)
    except cert_chain.CertificateError:
        return {"status": "not_genuine", "reason": "a certificate could not be read"}
    facts = {"security_level": found.level, "locked": found.locked, "boot_state": found.boot_state,
             "patch_levels": {"system": found.os_patch, "vendor": found.vendor_patch, "boot": found.boot_patch}}
    # A real key could sign more certificates below itself, so only the first one may carry an attestation.
    if any(item.attestation is not None for item in chain[1:]):
        return {**facts, "status": "not_genuine", "reason": "a second certificate claims to be an attestation"}
    if found.challenge != challenge:
        return {**facts, "status": "not_genuine", "reason": "it answers another question, not this one"}
    if not all(cert_chain.signed_by(item, parent) for item, parent in zip(chain, [*chain[1:], chain[-1]], strict=True)):
        return {**facts, "status": "not_genuine", "reason": "a signature in the certificate chain is wrong"}
    if found.level == "software":
        return {**facts, "status": "software_only"}
    if chain[-1].key_sha256 not in cert_chain.GOOGLE_ROOTS:
        return {**facts, "status": "unknown_root"}
    if revoked is not None and any(format(item.serial, "x") in revoked for item in chain):
        return {**facts, "status": "revoked"}
    if found.boot_state == "failed":
        return {**facts, "status": "boot_failed"}
    if found.locked is False:
        return {**facts, "status": "unlocked"}
    if found.locked and found.boot_state in {"verified", "self_signed"}:
        return {**facts, "status": "locked" if found.boot_state == "verified" else "locked_own_key"}
    return {**facts, "status": "unknown"}


def read_revoked() -> set[str]:
    """The serial numbers on Google's public list of withdrawn certificates. The request says nothing about the phone."""
    try:
        with urllib.request.urlopen(REVOKED_URL, timeout=20) as answer:
            data = answer.read(MAX_REVOKED + 1)
        entries = json.loads(data) if len(data) <= MAX_REVOKED else {}
        listed = {str(serial).lower().lstrip("0") for serial in entries["entries"]}
        if not listed:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise tagged(dev.DevelopmentError("Google's list of withdrawn certificates could not be read. Try again, or leave out "
                                          "--check-revoked."), "device.attest_unavailable") from exc
    return listed


@operation("Asking the phone's secure hardware")
def attest(serial: str, *, check_revoked: bool = False) -> dict[str, Any]:
    validate_target(serial)
    session = dev.Session(serial)

    def read(name: str) -> str:
        result = session.query(["shell", "getprop", name])
        if result["status"] != "observed":
            raise tagged(dev.DevelopmentError("The phone did not answer."), query_failure_id(result["status"], "device.command_failed"))
        return result["text"] or ""

    api = read("ro.build.version.sdk")
    if not re.fullmatch(r"[0-9]{1,3}", api):
        raise tagged(dev.DevelopmentError("The phone's Android version could not be read."), "device.command_failed")
    base = {"schema_version": 1, "serial": serial, "phone_says_locked": {"1": True, "0": False}.get(read("ro.boot.flash.locked")),
            "revocation_checked": False, "mutations": [], "note": NOTE}
    if int(api) < MIN_API:
        return _finish(base, {"status": "not_available", "reason": "this check needs Android 10 or newer"})
    revoked = read_revoked() if check_revoked else None
    adb = resolve_adb()
    if adb is None:
        raise tagged(dev.DevelopmentError("ADB is missing; run adapt setup."), "adb.not_found")
    challenge = secrets.token_bytes(32)
    try:
        bundle = helper_jar.load(RESOURCE, "adapt-attest", "AdaptAttest.java", ENTRY)
        command = _command(bundle, challenge)
        helper_jar.ensure(adb, serial, subprocess.run, bundle, "ADAPT's hardware check")
    except (helper_jar.HelperBundleError, helper_jar.HelperCopyError) as exc:
        raise tagged(dev.DevelopmentError(str(exc)), exc.failure_id) from exc
    answer = _guard_and_run(adb, serial, command, runner=subprocess.run, timeout=45, preflight_checked=[True])
    certificates, problem = parse_output(answer.get("stdout") or "")
    if problem:
        helper_jar.forget(serial, bundle)
        return _finish(base, {"status": "not_available", "reason": f"the phone reported {problem}"})
    base["revocation_checked"] = check_revoked
    return _finish(base, judge(certificates, challenge, revoked))


def _finish(base: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    status = result["status"]
    facts = {key: result.get(key) for key in ("security_level", "locked", "boot_state", "patch_levels")}
    trusted = status in TRUSTED
    says = base["phone_says_locked"]
    return {**base, "status": status, "exit_code": EXIT_CODES[status], "summary": SUMMARIES[status], "reason": result.get("reason"),
            **(facts if trusted else dict.fromkeys(facts)), "untrusted_claims": None if trusted else facts,
            "contradiction": trusted and says is not None and says != facts["locked"]}


def render(report: dict[str, Any]) -> list[str]:
    lines = [report["summary"]]
    if report["reason"]:
        lines.append(f"Why: {report['reason']}.")
    if report["contradiction"]:
        says = "locked" if report["phone_says_locked"] else "unlocked"
        lines.append(f"Android on this phone reports the opposite ({says}). Trust the secure hardware.")
    if report["patch_levels"]:
        shown = [f"{name} {_date(value)}" for name, value in report["patch_levels"].items() if _date(value)]
        signer = "a separate security chip" if report["security_level"] == "strongbox" else "the secure part of the processor"
        lines.append(f"Signed by {signer}." + (f" Patch levels it confirms: {', '.join(shown)}." if shown else ""))
    if report["status"] in {"locked", "locked_own_key"} and not report["revocation_checked"]:
        lines.append("Add --check-revoked to compare the certificates with Google's list of withdrawn ones.")
    return [*lines, report["note"]]


def _date(value: int | None) -> str | None:
    text = str(value or "")
    if not re.fullmatch(r"20[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])?", text):
        return None
    return "-".join(part for part in (text[:4], text[4:6], text[6:]) if part)


@detect_app.command("attest")
def attest_command(
    serial: str = typer.Option(..., "--serial", "-s", help="Exact transport name from `adapt devices`."),
    check_revoked: bool = typer.Option(False, "--check-revoked", help="Also download Google's public list of withdrawn certificates."),
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Ask the phone's secure hardware whether the bootloader is really locked."""
    context = FailureContext.from_runtime(command="detect attest")
    failure_id: str | None = None
    try:
        report = attest(serial, check_revoked=check_revoked)
        if report["exit_code"] == 2:
            failure_id = "device.attest_unavailable"
    except ValueError as exc:
        failure_id = classify(exc)
        report = {"schema_version": 1, "status": "refused", "exit_code": 2, "error": clean_device_text(str(exc))}
    if json_output:
        typer.echo(json.dumps(attach_failure(report, failure_id, context) if failure_id else report, indent=2))
    else:
        for line in [report["error"]] if "error" in report else render(report):
            typer.echo(line)
        if failure_id:
            emit_failure(failure_id, context)
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
