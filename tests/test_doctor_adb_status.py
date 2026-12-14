"""Tests for `adb_server_status` check and known Platform-Tools release warnings in `adapt doctor`.

Offline only: uses injected `DoctorEnv` fakes and monkeypatched readers; never touches port 5037
or spawns real adb processes.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import adapt_adb.doctor as doctor_mod
from adapt_adb.console import render_console_report
from adapt_adb.doctor import (
    CHECK_IDS,
    EXIT_MISSING_TOOLCHAIN,
    EXIT_OK,
    EXIT_UNSAFE_SHARED_SERVER,
    DebianUsbState,
    DoctorEnv,
    Server5037State,
    _setup_toolchain_usable,
    build_next_actions,
    render_doctor_human,
    run_doctor_checks,
    run_setup_workflow,
)


def _version_text(version: str, adb_path: Path) -> str:
    return (
        "Android Debug Bridge version 1.0.41\n"
        f"Version {version}-12345678\n"
        f"Installed as {adb_path}\n"
    )


def _make_env(
    tmp_path: Path,
    *,
    host_os: str = "windows",
    version: str = "37.0.3",
    listening: bool = True,
    server_state: Server5037State | None = None,
    server_status_output: dict[str, Any] | None = None,
    mdns_services_output: list[dict[str, Any]] | None = None,
) -> tuple[DoctorEnv, Path]:
    if host_os == "windows":
        home = tmp_path / "Users" / "example"
        local_app = home / "AppData" / "Local"
        pt_dir = local_app / "Android" / "platform-tools"
        adb_path = pt_dir / "adb.exe"
        environ = {"LOCALAPPDATA": str(local_app), "PATH": str(pt_dir)}
        arch = "AMD64"
    else:
        home = tmp_path / "home" / "example"
        pt_dir = home / ".local" / "share" / "android" / "platform-tools"
        adb_path = pt_dir / "adb"
        environ = {"PATH": f"{pt_dir}:/usr/bin"}
        arch = "x86_64"

    ver_raw = _version_text(version, adb_path)
    if server_state is None:
        if listening:
            server_state = Server5037State(
                listening=True,
                pid=4242,
                owner="HOST\\example" if host_os == "windows" else "example",
                owner_uid=None if host_os == "windows" else 1000,
                owner_matches_current_user=True,
                owner_is_root_or_system=False,
                server_exe=adb_path,
                server_version_raw=ver_raw,
            )
        else:
            server_state = Server5037State(listening=False)

    env = DoctorEnv(
        host_os=host_os,
        arch=arch,
        uid_is_root=False,
        elevated=False,
        home_dir=home,
        environ=environ,
        which_adb=adb_path,
        which_set=True,
        path_executables=[adb_path],
        existing_paths={adb_path, pt_dir},
        source_properties={pt_dir / "source.properties": f"Pkg.Revision={version}\n"},
        dpkg_owners={adb_path: None} if host_os != "windows" else None,
        version_outputs={adb_path: ver_raw},
        server_state=server_state,
        windows_pnp_devices=[] if host_os == "windows" else None,
        debian_usb_state=DebianUsbState() if host_os in ("debian", "linux") else None,
        devices_l_output="List of devices attached\n\n",
        server_status_output=server_status_output,
        mdns_services_output=mdns_services_output,
    )
    return env, adb_path


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(c for c in report["checks"] if c["id"] == check_id)


def _forbid_real_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Real adb_proto reader must not be called")

    monkeypatch.setattr(doctor_mod, "read_server_status", boom)
    monkeypatch.setattr(doctor_mod, "read_mdns_services", boom)


# ---------------------------------------------------------------------------
# Ordering & critical safety preconditions
# ---------------------------------------------------------------------------


def test_adb_server_status_is_immediately_before_devices_state(tmp_path: Path) -> None:
    assert CHECK_IDS[-2] == "adb_server_status"
    assert CHECK_IDS[-1] == "devices_state"
    env, _ = _make_env(tmp_path, listening=False)
    report = run_doctor_checks(env)
    ids = [c["id"] for c in report["checks"]]
    assert ids == list(CHECK_IDS)
    assert ids[-2] == "adb_server_status"
    assert ids[-1] == "devices_state"


def test_skips_without_calling_readers_when_nothing_is_listening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_real_readers(monkeypatch)
    env, _ = _make_env(
        tmp_path,
        listening=False,
        server_status_output={"version": "37.0.3", "usb_backend": "LIBADBUSB"},
        mdns_services_output=[],
    )
    report = run_doctor_checks(env)
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "skip"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert chk["remediation"] is None
    assert "listening" in chk["summary"].lower()
    assert env.server_status_invoked == []
    assert env.mdns_services_invoked == []
    assert not any("server-status" in cmd or "mdns" in cmd for cmd in env.commands_invoked)
    assert report["exit_code"] == EXIT_OK
    assert report["status"] == "ok"


@pytest.mark.parametrize(
    "server_state",
    [
        Server5037State(
            listening=True,
            pid=999,
            owner="root",
            owner_uid=0,
            owner_is_root_or_system=True,
            owner_matches_current_user=False,
        ),
        Server5037State(
            listening=True,
            pid=999,
            owner="other",
            owner_matches_current_user=False,
        ),
        Server5037State(
            listening=True,
            pid=999,
            owner="example",
            owner_matches_current_user=True,
            server_version_raw="Android Debug Bridge version 1.0.41\nVersion 35.0.2-12147458\n",
        ),
        Server5037State(
            listening=True,
            pid=999,
            owner=None,
            server_version_raw=None,
        ),
        Server5037State(listening=True, probe_error="listener inspection failed"),
    ],
)
def test_skips_without_calling_readers_when_server_is_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_state: Server5037State
) -> None:
    _forbid_real_readers(monkeypatch)
    env, _ = _make_env(
        tmp_path,
        host_os="debian",
        server_state=server_state,
        server_status_output={"version": "37.0.3"},
        mdns_services_output=[],
    )
    report = run_doctor_checks(env)
    assert report["exit_code"] == EXIT_UNSAFE_SHARED_SERVER
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "skip"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert env.server_status_invoked == []
    assert env.mdns_services_invoked == []
    assert env.devices_l_invoked == []


@pytest.mark.parametrize(
    "endpoint",
    [
        {"ADB_SERVER_SOCKET": "tcp:remote.example:5038"},
        {"ANDROID_ADB_SERVER_PORT": "5038"},
        {"ADB_SERVER_PORT": "5038"},
    ],
)
def test_skips_without_calling_readers_when_endpoint_is_non_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: dict[str, str]
) -> None:
    _forbid_real_readers(monkeypatch)
    env, _ = _make_env(
        tmp_path,
        listening=True,
        server_status_output={"version": "37.0.3"},
        mdns_services_output=[],
    )
    env.environ.update(endpoint)
    report = run_doctor_checks(env)
    assert report["exit_code"] == EXIT_UNSAFE_SHARED_SERVER
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "skip"
    assert chk["exit_code"] == EXIT_OK
    assert "non-default" in chk["summary"].lower()
    assert env.server_status_invoked == []
    assert env.mdns_services_invoked == []


def test_skips_without_calling_readers_when_adb_is_too_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_real_readers(monkeypatch)
    env, _ = _make_env(
        tmp_path,
        version="33.0.3",
        listening=True,
        server_status_output={"version": "33.0.3"},
        mdns_services_output=[],
    )
    report = run_doctor_checks(env)
    assert report["exit_code"] == EXIT_MISSING_TOOLCHAIN
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "skip"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert env.server_status_invoked == []
    assert env.mdns_services_invoked == []


def test_injected_env_without_outputs_does_not_fall_through_to_real_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_real_readers(monkeypatch)
    env, adb_path = _make_env(
        tmp_path,
        listening=True,
        server_status_output=None,
        mdns_services_output=None,
    )
    report = run_doctor_checks(env)
    assert env.server_status_invoked == [adb_path]
    assert env.mdns_services_invoked == [adb_path]
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "skip"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert chk["remediation"] is None
    assert report["exit_code"] == EXIT_OK


# ---------------------------------------------------------------------------
# Pass behavior, formatting, redaction, sanitization & bounds
# ---------------------------------------------------------------------------


def test_server_status_and_wireless_debugging_pass_output_and_privacy(
    tmp_path: Path,
) -> None:
    exe_path = "C:\\Users\\example\\AppData\\Local\\Android\\platform-tools\\adb.exe"
    log_path = "C:\\Users\\example\\AppData\\Local\\Temp\\adb.log"
    secret_instance_1 = "adb-FAKESERIAL0001-xyz123._adb-tls-connect._tcp"
    secret_instance_2 = "adb-FAKESERIAL0002-abc987._adb-tls-connect._tcp"
    pair_instance = "adb-FAKESERIAL0003-pair._adb-tls-pairing._tcp"

    env, adb_path = _make_env(
        tmp_path,
        listening=True,
        server_status_output={
            "version": "37.0.3",
            "build": "1",
            "usb_backend": "LIBADBUSB",
            "mdns_backend": "LIBADBMDNS",
            "mdns_enabled": True,
            "burst_mode": False,
            "trace_level": "",
            "executable_absolute_path": exe_path,
            "log_absolute_path": log_path,
        },
        mdns_services_output=[
            {
                "kind": "tls",
                "instance": secret_instance_1,
                "model": "Example Phone A",
                "sdk_full": "37.0",
                "protocol_version": "2.0",
                "known_device": True,
            },
            {
                "kind": "tls",
                "instance": secret_instance_2,
                "model": "Example Phone B",
                "sdk_full": "35.0",
                "protocol_version": "1",
                "known_device": False,
            },
            {
                "kind": "pair",
                "instance": pair_instance,
                "model": "Should Not Appear Pair",
                "sdk_full": "37.0",
                "protocol_version": "2.0",
                "known_device": False,
            },
            {
                "kind": "tcp",
                "instance": "adb-FAKESERIAL0004._adb._tcp",
                "model": "Should Not Appear Tcp",
                "sdk_full": "34.0",
                "protocol_version": "1",
                "known_device": True,
            },
        ],
    )
    report = run_doctor_checks(env)
    assert env.server_status_invoked == [adb_path]
    assert env.mdns_services_invoked == [adb_path]
    assert report["exit_code"] == EXIT_OK
    assert report["status"] == "ok"

    chk = _check(report, "adb_server_status")
    assert chk["status"] == "pass"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert chk["remediation"] is None
    assert chk["summary"] == (
        "adb server 37.0.3: USB backend LIBADBUSB, mDNS LIBADBMDNS (on), burst mode off. "
        "adb lists 2 phones with wireless debugging (1 on version 2.0); entries can outlast the phone going to sleep."
    )

    # JSON details include paths in details.server, but never in human output
    srv_details = chk["details"]["server"]
    assert srv_details["version"] == "37.0.3"
    assert srv_details["usb_backend"] == "LIBADBUSB"
    assert srv_details["mdns_backend"] == "LIBADBMDNS"
    assert srv_details["mdns_enabled"] is True
    assert srv_details["burst_mode"] is False
    assert srv_details["executable_absolute_path"] == exe_path
    assert srv_details["log_absolute_path"] == log_path

    plain_human = render_doctor_human(report)
    tty_human = render_console_report(report, build_next_actions(report), width=120, color=False)
    for human in (chk["summary"], plain_human, tty_human):
        assert exe_path not in human
        assert log_path not in human
    assert "ADB server status" in tty_human

    # Only kind=="tls" services appear, with exact keys and NO instance names anywhere
    wd = chk["details"]["wireless_debugging"]
    assert wd == [
        {
            "model": "Example Phone A",
            "protocol_version": "2.0",
            "sdk_full": "37.0",
            "known_device": True,
        },
        {
            "model": "Example Phone B",
            "protocol_version": "1",
            "sdk_full": "35.0",
            "known_device": False,
        },
    ]
    serialized = json.dumps(report)
    assert "FAKESERIAL0001" not in serialized
    assert "FAKESERIAL0002" not in serialized
    assert "FAKESERIAL0003" not in serialized
    assert "FAKESERIAL0004" not in serialized
    assert "Should Not Appear" not in serialized


def test_omits_unreported_server_fields_and_handles_empty_wireless_list(tmp_path: Path) -> None:
    env, _ = _make_env(
        tmp_path,
        listening=True,
        server_status_output={
            "version": "36.0.2",
            "build": None,
            "usb_backend": "LIBUSB",
            "mdns_backend": None,
            "mdns_enabled": None,
            "burst_mode": None,
            "trace_level": None,
            "executable_absolute_path": None,
            "log_absolute_path": None,
        },
        mdns_services_output=[
            {"kind": "pair", "instance": "adb-PAIRONLY", "model": "Ignored", "sdk_full": None,
             "protocol_version": None, "known_device": False},
        ],
    )
    report = run_doctor_checks(env)
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "pass"
    assert chk["details"]["wireless_debugging"] == []
    assert chk["summary"].startswith("adb server 36.0.2: USB backend LIBUSB.")
    assert "mDNS" not in chk["summary"]
    assert "burst mode" not in chk["summary"]
    assert "none exist" in chk["summary"].lower()
    assert "sleeping" in chk["summary"].lower()


def test_wireless_debugging_model_sanitized_and_list_capped_at_20(tmp_path: Path) -> None:
    dirty_model = "Evil\x1b[2J\r\n\t\x00\x7f\x9b" + ("M" * 80)
    services = [
        {
            "kind": "tls",
            "instance": f"adb-SYNTHETIC-{i}",
            "model": dirty_model if i == 0 else f"Phone {i}",
            "sdk_full": "37.0",
            "protocol_version": "2.0" if i % 2 == 0 else "1",
            "known_device": True,
        }
        for i in range(25)
    ]
    env, _ = _make_env(
        tmp_path,
        listening=True,
        server_status_output=None,
        mdns_services_output=services,
    )
    report = run_doctor_checks(env)
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "pass"
    assert chk["details"]["server"] is None
    wd = chk["details"]["wireless_debugging"]
    assert len(wd) == 20
    first_model = wd[0]["model"]
    assert len(first_model) == 64
    assert all(ord(ch) >= 0x20 and not (0x7F <= ord(ch) <= 0x9F) for ch in first_model)
    assert "SYNTHETIC" not in json.dumps(report)


def test_live_env_none_calls_adb_proto_readers_only_when_listening_and_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pt_dir = tmp_path / "AppData" / "Local" / "Android" / "platform-tools"
    pt_dir.mkdir(parents=True)
    adb_exe = pt_dir / "adb.exe"
    adb_exe.write_bytes(b"fake")
    (pt_dir / "source.properties").write_text("Pkg.Revision=37.0.3\n", encoding="utf-8")
    ver_out = _version_text("37.0.3", adb_exe)

    monkeypatch.setattr(doctor_mod.sys, "platform", "win32")
    monkeypatch.setattr(doctor_mod.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(doctor_mod.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("PATH", str(pt_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.delenv("ADB_SERVER_SOCKET", raising=False)
    monkeypatch.delenv("ANDROID_ADB_SERVER_PORT", raising=False)
    monkeypatch.delenv("ADB_SERVER_PORT", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name, path=None: str(adb_exe) if "adb" in name.lower() else None)
    monkeypatch.setattr(doctor_mod, "_is_windows_admin", lambda: False)
    monkeypatch.setattr(
        doctor_mod,
        "_probe_server_5037",
        lambda *a, **kw: Server5037State(
            listening=True,
            pid=1234,
            owner="HOST\\example",
            owner_matches_current_user=True,
            owner_is_root_or_system=False,
            server_exe=adb_exe,
            server_version_raw=ver_out,
        ),
    )
    monkeypatch.setattr(doctor_mod, "_probe_windows_pnp", lambda: ([], None))
    monkeypatch.setattr(
        doctor_mod.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=ver_out if "version" in cmd else "List of devices attached\n\n",
            stderr="",
        ),
    )

    calls: list[str] = []
    monkeypatch.setattr(
        doctor_mod,
        "read_server_status",
        lambda adb, **kw: calls.append("server-status") or {
            "version": "37.0.3",
            "build": "1",
            "usb_backend": "LIBADBUSB",
            "mdns_backend": "LIBADBMDNS",
            "mdns_enabled": True,
            "burst_mode": False,
            "trace_level": "",
            "executable_absolute_path": str(adb),
            "log_absolute_path": None,
        },
    )
    monkeypatch.setattr(
        doctor_mod,
        "read_mdns_services",
        lambda adb, **kw: calls.append("mdns") or [],
    )

    report = run_doctor_checks(None)
    assert calls == ["server-status", "mdns"]
    chk = _check(report, "adb_server_status")
    assert chk["status"] == "pass"
    assert chk["exit_code"] == EXIT_OK
    assert "adb server 37.0.3: USB backend LIBADBUSB" in chk["summary"]


# ---------------------------------------------------------------------------
# Known Platform-Tools release warnings inside `adb_version`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host_os", ["windows", "debian", "linux"])
@pytest.mark.parametrize(
    ("version", "issue_number"),
    [
        ("36.0.1", "439152273"),
        ("37.0.2", "582407438"),
    ],
)
def test_withdrawn_canary_releases_warn_with_known_issue_details(
    tmp_path: Path, host_os: str, version: str, issue_number: str
) -> None:
    env, _ = _make_env(tmp_path, host_os=host_os, version=version, listening=False)
    report = run_doctor_checks(env)
    assert report["exit_code"] == EXIT_OK
    assert report["status"] == "ok"

    chk = _check(report, "adb_version")
    assert chk["status"] == "warn"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] == "adb.release_known_issue"
    assert chk["remediation"] is None
    known_issue = chk["details"]["known_issue"]
    assert known_issue["versions"] == [version]
    assert issue_number in known_issue["summary"]
    assert known_issue["source"].startswith("https://developer.android.com/tools/releases/platform-tools")
    assert "install canary" not in known_issue["summary"].lower()


@pytest.mark.parametrize("host_os", ["debian", "linux"])
def test_36_0_0_warns_on_linux_hosts_for_libusb_default(tmp_path: Path, host_os: str) -> None:
    env, _ = _make_env(tmp_path, host_os=host_os, version="36.0.0", listening=False)
    report = run_doctor_checks(env)
    assert report["exit_code"] == EXIT_OK

    chk = _check(report, "adb_version")
    assert chk["status"] == "warn"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] == "adb.release_known_issue"
    assert chk["remediation"] is None
    known_issue = chk["details"]["known_issue"]
    assert known_issue["versions"] == ["36.0.0"]
    assert "linux" in known_issue["summary"].lower()
    assert "36.0.2" in known_issue["summary"]
    assert known_issue["source"].startswith("https://developer.android.com/tools/releases/platform-tools")


@pytest.mark.parametrize("host_os", ["windows", "macos"])
def test_36_0_0_does_not_warn_on_windows_or_macos(tmp_path: Path, host_os: str) -> None:
    env, _ = _make_env(
        tmp_path,
        host_os=host_os,
        version="36.0.0",
        listening=False,
        server_state=Server5037State(probe_error="no /proc") if host_os == "macos" else None,
    )
    report = run_doctor_checks(env)
    chk = _check(report, "adb_version")
    assert chk["status"] == "pass"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert "known_issue" not in chk["details"]


@pytest.mark.parametrize("version", ["34.0.0", "34.0.5", "35.0.2", "36.0.2", "37.0.0", "37.0.1", "37.0.3"])
@pytest.mark.parametrize("host_os", ["windows", "debian"])
def test_other_supported_releases_pass_without_known_issue_warning(
    tmp_path: Path, host_os: str, version: str
) -> None:
    env, _ = _make_env(tmp_path, host_os=host_os, version=version, listening=False)
    report = run_doctor_checks(env)
    chk = _check(report, "adb_version")
    assert chk["status"] == "pass"
    assert chk["exit_code"] == EXIT_OK
    assert chk["failure_id"] is None
    assert "known_issue" not in chk["details"]


@pytest.mark.parametrize(
    ("host_os", "version"),
    [
        ("windows", "36.0.1"),
        ("windows", "37.0.2"),
        ("debian", "36.0.0"),
        ("debian", "37.0.2"),
    ],
)
def test_withdrawn_or_warned_release_remains_usable_for_setup(
    tmp_path: Path, host_os: str, version: str
) -> None:
    env, _ = _make_env(tmp_path, host_os=host_os, version=version, listening=False)
    doctor_report = run_doctor_checks(env)
    assert _check(doctor_report, "adb_version")["status"] == "warn"
    assert _check(doctor_report, "adb_version")["exit_code"] == EXIT_OK
    assert _setup_toolchain_usable(doctor_report) is True

    setup_report = run_setup_workflow(
        env,
        yes=True,
        downloader=lambda *_a, **_kw: pytest.fail("setup must not download when toolchain is usable"),
    )
    assert setup_report["setup"]["action"] == "noop_already_healthy"
    assert setup_report["exit_code"] == EXIT_OK
    assert _setup_toolchain_usable(setup_report) is True
