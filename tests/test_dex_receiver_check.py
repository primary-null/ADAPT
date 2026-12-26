"""Offline tests for `adapt dex receiver-check [--exe PATH] [--json]`.

Nothing here runs netsh, tasklist, cargo, rustup, binds port 7236, starts the receiver,
or touches any network or phone: every host probe is faked.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import dex_receiver as dr
from adapt_adb.cli import app

runner = CliRunner()
REAL_CHECK_WIRELESS_DISPLAY = dr._check_wireless_display
REAL_CHECK_RUST_TOOLCHAIN = dr._check_rust_toolchain

try:
    from tests.test_failure_guide import FORBIDDEN
except Exception:  # pragma: no cover
    FORBIDDEN = []

EXTRA_FORBIDDEN = [re.compile(p, re.IGNORECASE) for p in (
    r"taskkill", r"stop-process", r"\bkill\b", r"end task",
    r"disable\b[^.\n]*firewall", r"turn off\b[^.\n]*firewall",
    r"netsh\s+advfirewall", r"\brun\b[^.\n]*\bas administrator\b",
)]

ENGLISH_NETSH_YES = """
Interface name: Wi-Fi

    Driver                    : Fake Wi-Fi Adapter
    Vendor                    : Example Corp
    Type                      : Native Wi-Fi Driver
    Hosted network supported  : No
    Wireless Display Supported: Yes (Graphics Driver: Yes, Wi-Fi Driver: Yes)
"""

ENGLISH_NETSH_NO_WIFI = """
Interface name: Wi-Fi

    Driver                    : Legacy Adapter
    Wireless Display Supported: No  (Graphics Driver: Yes, Wi-Fi Driver: No)
"""

ENGLISH_NETSH_NO_GFX = """
Interface name: Wi-Fi

    Wireless Display Supported: No  (Graphics Driver: No, Wi-Fi Driver: Yes)
"""

ENGLISH_NETSH_NO_BOTH = """
Interface name: Wi-Fi

    Wireless Display Supported: No  (Graphics Driver: No, Wi-Fi Driver: No)
"""

GERMAN_NETSH = """
Schnittstellenname: WLAN

    Treiber                   : Fake Wi-Fi Adapter
    Drahtlose Anzeige unterstuetzt: Ja (Grafiktreiber: Ja, WLAN-Treiber: Ja)
"""

FRENCH_NETSH = """
Nom de l'interface : Wi-Fi

    Affichage sans fil pris en charge : Oui (Pilote graphique : Oui, Pilote Wi-Fi : Oui)
"""


def forbid(*args, **kwargs):
    pytest.fail("Unexpected subprocess or socket operation")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Block all real subprocesses, sockets and host state; default to a clean Windows 11 x64 PC."""
    monkeypatch.setattr(dr.subprocess, "Popen", forbid)
    monkeypatch.setattr(dr.subprocess, "run", forbid)
    monkeypatch.setattr(dr.os, "kill", forbid)
    monkeypatch.setattr(dr, "_is_windows", lambda: True)
    monkeypatch.setattr(dr, "_windows_version", lambda: (10, 0, 26100, "AMD64"))
    monkeypatch.setattr(dr, "port_state", lambda port=dr.RECEIVER_PORT: "free")
    monkeypatch.setattr(dr, "receiver_processes", lambda: [])
    monkeypatch.setattr(dr, "_pinned_rust_toolchain", lambda: "1.99.1")
    monkeypatch.setattr(dr, "_check_wireless_display", lambda env: dr._check_item(
        "wireless_display", "Wi-Fi Wireless Display", "ok",
        "A Wi-Fi adapter reports Wireless Display Supported: Yes (Graphics Driver: Yes, Wi-Fi Driver: Yes); driver hint only.",
        "No action needed.",
    ))
    monkeypatch.setattr(dr, "_check_rust_toolchain", lambda env: dr._check_item(
        "rust_toolchain", "Rust toolchain", "ok",
        "Rust toolchain is present (cargo found; pinned toolchain 1.99.1 is installed).",
        "Build dexdesk.exe with 'powershell -NoProfile -File scripts\\build_receiver.ps1'.",
    ))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "Users" / "SecretAccount"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Users" / "SecretAccount" / "AppData" / "Local"))


def _by_id(report: dict) -> dict[str, dict]:
    return {item["id"]: item for item in report["checks"]}


# ---------------------------------------------------------------------------
# Overall readiness and CLI
# ---------------------------------------------------------------------------

def test_receiver_check_all_ok_without_exe_checks_rust_not_exe():
    report = dr.receiver_check()
    assert report["status"] == "checked"
    assert report["read_only"] is True and report["changes_performed"] is False and report["runs_nothing"] is True
    assert report["overall"] == "ok" and report["ready"] is True and dr.exit_code(report) == 0
    assert dr.report_failure_id(report) is None
    checks = _by_id(report)
    assert list(checks) == ["windows_version", "wireless_display", "port_7236", "receiver_process", "rust_toolchain"]
    assert all(item["status"] == "ok" and item["next_step"] for item in report["checks"])
    result = runner.invoke(app, ["dex", "receiver-check", "--json"])
    assert result.exit_code == 0 and result.stderr == ""
    assert json.loads(result.stdout)["overall"] == "ok"
    human = runner.invoke(app, ["dex", "receiver-check"])
    assert human.exit_code == 0 and human.stderr == ""
    assert dr.HEADER in human.stdout and "Readiness check: ready" in human.stdout
    assert "build_receiver.ps1" in human.stdout


def test_receiver_check_with_valid_exe_skips_rust_and_shortens_home_path(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "SecretAccount"
    exe = home / "ADAPT" / "target" / "release" / "dexdesk.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(dr, "_check_rust_toolchain", lambda env: pytest.fail("should not check Rust when --exe is given"))
    report = dr.receiver_check(exe=str(exe))
    assert report["overall"] == "ok" and dr.exit_code(report) == 0
    checks = _by_id(report)
    assert list(checks) == ["windows_version", "wireless_display", "port_7236", "receiver_process", "receiver_exe"]
    assert checks["receiver_exe"]["status"] == "ok"
    assert report["exe"] == "~/ADAPT/target/release/dexdesk.exe"
    blob = json.dumps(report) + dr.render_check(report)
    assert "SecretAccount" not in blob and str(home) not in blob
    res = runner.invoke(app, ["dex", "receiver-check", "--exe", str(exe)])
    assert res.exit_code == 0 and "SecretAccount" not in res.stdout and "receiver-start" in res.stdout


def test_receiver_check_exe_problems_missing_wrong_name_and_directory(tmp_path):
    home = tmp_path / "Users" / "SecretAccount"
    missing = home / "missing" / "dexdesk.exe"
    rep = dr.receiver_check(exe=str(missing))
    assert rep["overall"] == "problem" and dr.exit_code(rep) == 1
    assert _by_id(rep)["receiver_exe"]["status"] == "problem"
    assert "SecretAccount" not in json.dumps(rep) and "~/missing/dexdesk.exe" in _by_id(rep)["receiver_exe"]["summary"]

    wrong = home / "other.exe"
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(b"MZ")
    rep_wrong = dr.receiver_check(exe=str(wrong))
    assert rep_wrong["overall"] == "problem" and _by_id(rep_wrong)["receiver_exe"]["status"] == "problem"
    assert "dexdesk.exe" in _by_id(rep_wrong)["receiver_exe"]["next_step"]
    assert "SecretAccount" not in json.dumps(rep_wrong)

    folder = home / "dir" / "dexdesk.exe"
    folder.mkdir(parents=True)
    rep_dir = dr.receiver_check(exe=str(folder))
    assert _by_id(rep_dir)["receiver_exe"]["status"] == "problem"

    rep_bad = dr.receiver_check(exe="bad\x00path")
    assert _by_id(rep_bad)["receiver_exe"]["status"] == "problem"


# ---------------------------------------------------------------------------
# Windows version check
# ---------------------------------------------------------------------------

def test_windows_version_variants(monkeypatch):
    monkeypatch.setattr(dr, "_windows_version", lambda: (10, 0, 19045, "AMD64"))
    w10 = _by_id(dr.receiver_check())["windows_version"]
    assert w10["status"] == "ok" and "Windows 10" in w10["summary"]

    monkeypatch.setattr(dr, "_windows_version", lambda: (6, 3, 9600, "AMD64"))
    old = _by_id(dr.receiver_check())["windows_version"]
    assert old["status"] == "problem" and "older than Windows 10" in old["summary"]

    monkeypatch.setattr(dr, "_windows_version", lambda: (10, 0, 22631, "x86"))
    x86 = _by_id(dr.receiver_check())["windows_version"]
    assert x86["status"] == "problem" and "32-bit" in x86["summary"]

    monkeypatch.setattr(dr, "_windows_version", lambda: (10, 0, 26100, "ARM64"))
    arm = _by_id(dr.receiver_check())["windows_version"]
    assert arm["status"] == "unknown" and "ARM64" in arm["summary"]

    monkeypatch.setattr(dr, "_is_windows", lambda: False)
    non_win = dr.receiver_check()
    assert non_win["overall"] == "problem" and dr.exit_code(non_win) == 1
    assert _by_id(non_win)["windows_version"]["status"] == "problem"
    assert _by_id(non_win)["port_7236"]["status"] == "unknown"
    assert _by_id(non_win)["receiver_process"]["status"] == "unknown"


# ---------------------------------------------------------------------------
# netsh wlan show drivers defensive parsing (localised -> unknown, never no)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    (ENGLISH_NETSH_YES, "ok"),
    ("    Wireless Display Supported: Yes\n", "ok"),
    (ENGLISH_NETSH_NO_WIFI, "problem"),
    (ENGLISH_NETSH_NO_GFX, "problem"),
    (ENGLISH_NETSH_NO_BOTH, "problem"),
    (ENGLISH_NETSH_NO_WIFI + "\n" + ENGLISH_NETSH_YES, "ok"),
    (GERMAN_NETSH, "unknown"),
    (FRENCH_NETSH, "unknown"),
    ("Wireless Display Supported: Ja\n", "unknown"),
    ("Wireless Display Supported: Yes (Graphics Driver: Yes, Wi-Fi Driver: No)\n", "unknown"),
    ("", "unknown"),
])
def test_parse_netsh_wireless_display_handles_english_and_localised_safely(text, expected):
    status, summary, next_step, _ = dr._parse_netsh_wireless_display(text)
    assert status == expected and summary and next_step


def test_wireless_display_subprocess_uses_system32_netsh_timeout_and_leaks_no_private_data(tmp_path, monkeypatch):
    system32 = tmp_path / "System32"
    system32.mkdir()
    (system32 / "netsh.exe").write_bytes(b"MZ")
    env = {"SystemRoot": str(tmp_path)}
    seen = []

    secret_output = (
        "Interface name: MyHomeWiFi_SSID_Secret\n"
        "    Physical address: AA:BB:CC:DD:EE:FF\n"
        "    Driver : C:\\Users\\SecretAccount\\driver.sys\n"
        "    Wireless Display Supported: Yes (Graphics Driver: Yes, Wi-Fi Driver: Yes)\n"
    )

    def fake_run(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, secret_output, "")

    monkeypatch.setattr(dr.subprocess, "run", fake_run)
    item = REAL_CHECK_WIRELESS_DISPLAY(env)
    assert item["status"] == "ok"
    assert seen[0][0] == [str(system32 / "netsh.exe"), "wlan", "show", "drivers"]
    assert not seen[0][1].get("shell") and seen[0][1]["timeout"] == dr.CHECK_TIMEOUT_SECONDS
    blob = json.dumps(item)
    for secret in ("MyHomeWiFi_SSID_Secret", "AA:BB:CC:DD:EE:FF", "SecretAccount", "driver.sys"):
        assert secret not in blob


def test_wireless_display_handles_netsh_errors_and_timeouts(tmp_path, monkeypatch):
    system32 = tmp_path / "System32"
    system32.mkdir()
    (system32 / "netsh.exe").write_bytes(b"MZ")
    env = {"SystemRoot": str(tmp_path)}

    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 1, "There is no wireless interface on the system.\n", ""))
    assert REAL_CHECK_WIRELESS_DISPLAY(env)["status"] == "problem"

    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 1, "The Wireless AutoConfig Service (wlansvc) is not running.\n", ""))
    assert REAL_CHECK_WIRELESS_DISPLAY(env)["status"] == "problem"

    # Localised non-zero output -> unknown, never problem
    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 1, "Der Dienst fuer automatische WLAN-Konfiguration wird nicht ausgefuehrt.\n", ""))
    assert REAL_CHECK_WIRELESS_DISPLAY(env)["status"] == "unknown"

    def boom(argv, **k):
        raise subprocess.TimeoutExpired(argv, dr.CHECK_TIMEOUT_SECONDS)

    monkeypatch.setattr(dr.subprocess, "run", boom)
    assert REAL_CHECK_WIRELESS_DISPLAY(env)["status"] == "unknown"


# ---------------------------------------------------------------------------
# Port and process checks (reusing existing helpers)
# ---------------------------------------------------------------------------

def test_port_and_process_checks_reuse_helpers(monkeypatch):
    monkeypatch.setattr(dr, "port_state", lambda port=dr.RECEIVER_PORT: "in_use")
    monkeypatch.setattr(dr, "receiver_processes", lambda: [])
    rep = dr.receiver_check()
    assert rep["overall"] == "problem" and dr.exit_code(rep) == 1
    assert _by_id(rep)["port_7236"]["status"] == "problem"
    assert "Wireless Display" in _by_id(rep)["port_7236"]["next_step"]
    assert _by_id(rep)["receiver_process"]["status"] == "ok"

    monkeypatch.setattr(dr, "receiver_processes", lambda: [4242, 4243])
    rep_both = dr.receiver_check()
    assert _by_id(rep_both)["receiver_process"]["status"] == "problem"
    assert "4242" in _by_id(rep_both)["receiver_process"]["summary"] and "1 more" in _by_id(rep_both)["receiver_process"]["summary"]
    assert "receiver-stop --yes" in _by_id(rep_both)["port_7236"]["next_step"]

    monkeypatch.setattr(dr, "port_state", lambda port=dr.RECEIVER_PORT: "denied")
    monkeypatch.setattr(dr, "receiver_processes", lambda: [])
    rep_denied = dr.receiver_check()
    assert _by_id(rep_denied)["port_7236"]["status"] == "problem"
    assert "excludedportrange" in _by_id(rep_denied)["port_7236"]["next_step"]

    monkeypatch.setattr(dr, "port_state", lambda port=dr.RECEIVER_PORT: "unknown")
    monkeypatch.setattr(dr, "receiver_processes", lambda: None)
    rep_unk = dr.receiver_check()
    assert rep_unk["overall"] == "unknown" and dr.exit_code(rep_unk) == 2
    assert _by_id(rep_unk)["port_7236"]["status"] == "unknown"
    assert _by_id(rep_unk)["receiver_process"]["status"] == "unknown"


# ---------------------------------------------------------------------------
# Rust toolchain check (only when --exe is omitted)
# ---------------------------------------------------------------------------

def test_rust_toolchain_check_missing_pinned_present_and_standalone(tmp_path, monkeypatch):
    # Missing cargo everywhere
    empty_home = tmp_path / "Users" / "SecretAccount"
    empty_home.mkdir(parents=True)
    monkeypatch.setattr(dr.shutil, "which", lambda name, path=None: None)
    missing = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert missing["status"] == "problem" and "rustup" in missing["next_step"]
    assert "SecretAccount" not in json.dumps(missing)

    # cargo + rustup present under ~/.cargo/bin, pinned installed
    cargo_bin = empty_home / ".cargo" / "bin"
    cargo_bin.mkdir(parents=True)
    (cargo_bin / "cargo.exe").write_bytes(b"MZ")
    (cargo_bin / "rustup.exe").write_bytes(b"MZ")
    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, "stable-x86_64-pc-windows-gnu\n1.99.1-x86_64-pc-windows-gnu (default)\n", ""))
    ok = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert ok["status"] == "ok" and "1.99.1" in ok["summary"]
    assert "SecretAccount" not in json.dumps(ok)

    # cargo + rustup present, but only 1.99.10 installed (must NOT falsely match 1.99.1!)
    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, "1.99.10-x86_64-pc-windows-gnu\n", ""))
    wrong_ver = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert wrong_ver["status"] == "problem" and "rustup toolchain install 1.99.1" in wrong_ver["next_step"]

    # Standalone cargo without rustup
    (cargo_bin / "rustup.exe").unlink()
    versions = {"cargo.exe": "cargo 1.99.1 (abc1234 2026-01-01)\n", "rustc.exe": "rustc 1.99.1 (abc1234 2026-01-01)\n"}
    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, versions[Path(argv[0]).name], ""))
    # build_receiver.ps1 refuses to build without rustc, so this is not ready.
    no_compiler = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert no_compiler["status"] == "problem" and "rustc" in no_compiler["summary"]

    (cargo_bin / "rustc.exe").write_bytes(b"MZ")
    versions["rustc.exe"] = "rustc 1.85.0 (abc1234 2025-01-01)\n"
    old_compiler = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert old_compiler["status"] == "unknown" and "1.85.0" in old_compiler["summary"]

    versions["rustc.exe"] = "rustc 1.99.1 (abc1234 2026-01-01)\n"
    standalone_ok = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert standalone_ok["status"] == "ok" and "1.99.1" in standalone_ok["summary"]

    monkeypatch.setattr(dr.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, "cargo 1.85.0 (abc1234 2025-01-01)\n", ""))
    standalone_other = REAL_CHECK_RUST_TOOLCHAIN({"PATH": "", "USERPROFILE": str(empty_home)})
    assert standalone_other["status"] == "unknown"


# ---------------------------------------------------------------------------
# Safety: no forbidden advice anywhere in receiver-check output
# ---------------------------------------------------------------------------

def test_receiver_check_contains_no_forbidden_advice(tmp_path, monkeypatch):
    reports = [dr.receiver_check()]
    monkeypatch.setattr(dr, "port_state", lambda port=dr.RECEIVER_PORT: "in_use")
    monkeypatch.setattr(dr, "receiver_processes", lambda: [999])
    reports.append(dr.receiver_check(exe=str(tmp_path / "missing" / "dexdesk.exe")))
    monkeypatch.setattr(dr, "_is_windows", lambda: False)
    reports.append(dr.receiver_check())
    for report in reports:
        text = json.dumps(report) + "\n" + dr.render_check(report)
        for pattern in [*FORBIDDEN, *EXTRA_FORBIDDEN]:
            assert not pattern.search(text), (pattern.pattern, text)
