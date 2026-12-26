"""Offline tests for pc-probe and pc-attach display-flag fallback (Android 16/17) and re-checks.

Covers:
- Galaxy S25 Ultra (Android 17 / One UI 9, API 37): absent desktopmode service, wireless DeX display flags.
- Galaxy Tab S8 (Android 16 / One UI 8, API 36): absent desktopmode service, wireless DeX and idle/own-screen refusals.
- Galaxy Z Fold3 (Android 13 / API 33): desktopmode helper path preserved, service-present failures never fall back.
- Strict refusals for missing, generic/virtual, ambiguous, contradictory and unobserved (wired-like) flag states.
- Pre-launch display re-check in pc-attach when display IDs change or drop before scrcpy starts.
- MAC-style hardware address scrubbing across both helper and display-flag outputs.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from adapt_adb import dex, dex_pc as pc
from adapt_adb.cli import app
from tests.test_dex_display_flag_evidence import (
    ABSENT_MESSAGE,
    BUILT_IN,
    DISPLAYS_IDLE_ONLY_BUILT_IN,
    DISPLAYS_NO_FLAGS,
    DISPLAYS_WIRELESS_DEX,
    EXTERNAL_DEX_FLAGS,
    EXTERNAL_HOSTING,
    PLAIN_EXTERNAL,
    RECEIVER,
    SECOND_RECEIVER,
    WIRELESS_DEX,
    display_block,
    dump,
)
from tests.test_dex_real_firmware import ACTIVE_REAL, IDLE_REAL


def forbid(*args, **kwargs):
    pytest.fail("Unexpected live process or device operation")


def _binding(identity: pc.dev_options.DeviceIdentity) -> str:
    return hashlib.sha256(json.dumps(asdict(identity), sort_keys=True).encode("utf-8")).hexdigest()


@pytest.fixture
def pc_env(tmp_path, monkeypatch):
    identity = pc.dev_options.DeviceIdentity("synthetic-physical", "synthetic-build", 0)
    monkeypatch.setattr(pc.dev_options, "_read_identity", lambda *a: identity)
    monkeypatch.setattr(pc.dev_options, "_resolve_adb_path", lambda *a: Path("chosen-adb"))
    monkeypatch.setattr(pc.dev_options, "_LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(pc, "helper_path", lambda: Path("mock-helper.jar"))
    monkeypatch.setattr(pc, "resolve_scrcpy", lambda *a: Path("chosen-scrcpy"))
    monkeypatch.setattr(pc, "_check_scrcpy_version", lambda *a: "5.1.0")
    monkeypatch.setattr(pc, "_default_snapshot", lambda: tmp_path / "attach.json")
    monkeypatch.setattr(pc.time, "sleep", lambda *a: None)
    return identity, tmp_path


def _install_absent_service_device(
    monkeypatch,
    *,
    api: str,
    display_dump: str,
    desktop_outcome: tuple[int, str, str] = (0, "", ABSENT_MESSAGE),
    display_returncode: int = 0,
    display_stderr: str = "",
    helper_error_id: str = "dexpc.helper_state_unrecognized",
):
    """Simulate a Samsung device whose helper cannot read desktopmode state."""
    adb_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    def fake_adb(adb, serial, args):
        adb_calls.append(list(args))
        if args == ["shell", "getprop", "ro.product.manufacturer"]:
            return "samsung"
        if args == ["shell", "getprop", "ro.build.version.sdk"]:
            return api
        if args[:1] == ["push"]:
            return "1 file pushed"
        if "app_process" in args:
            raise pc.tagged(pc.PcSessionError("helper failed"), helper_error_id)
        if args[:2] == ["shell", "rm"]:
            return ""
        raise AssertionError(f"Unexpected _adb call: {args!r}")

    def fake_run(argv, timeout):
        run_calls.append(list(argv))
        if argv[-2:] == ["dumpsys", "desktopmode"]:
            rc, out, err = desktop_outcome
            return subprocess.CompletedProcess(argv, rc, out, err)
        if argv[-2:] == ["dumpsys", "display"]:
            return subprocess.CompletedProcess(argv, display_returncode, display_dump, display_stderr)
        raise AssertionError(f"Unexpected _run_process call: {argv!r}")

    monkeypatch.setattr(pc, "_adb", fake_adb)
    monkeypatch.setattr(pc, "_run_process", fake_run)
    return adb_calls, run_calls


# --- shared detection function --------------------------------------------------


def test_dex_pc_shares_the_single_display_flag_detection_function_from_dex():
    assert pc.evaluate_display_flag_evidence is dex.evaluate_display_flag_evidence
    assert pc.probe_display_flag_fallback is dex.probe_display_flag_fallback


# --- Galaxy S25 Ultra (Android 17 / One UI 9, API 37) ---------------------------


@pytest.mark.parametrize(
    "desktop_outcome",
    [
        (0, "", ABSENT_MESSAGE),
        (0, ABSENT_MESSAGE + "\n", ""),
        (1, "", ABSENT_MESSAGE),
    ],
)
def test_s25_ultra_api37_pc_probe_confirms_single_wireless_dex_display_from_flags(
    pc_env, monkeypatch, desktop_outcome
):
    identity, _ = pc_env
    adb_calls, run_calls = _install_absent_service_device(
        monkeypatch, api="37", display_dump=DISPLAYS_WIRELESS_DEX, desktop_outcome=desktop_outcome
    )

    report = pc.runtime_probe("SERIAL-S25U", yes=True)

    assert report["schema_version"] == 1
    assert report["status"] == "observed"
    assert report["serial"] == "SERIAL-S25U"
    assert report["api"] == 37
    assert report["identity_binding"] == _binding(identity)
    assert report["temporary_helper_removed"] is True
    assert report["display_changes"] is False
    assert report["evidence_source"] == "dumpsys_display_flags"
    assert report["confirmed_display_id"] == 6
    assert any(args[:2] == ["shell", "rm"] for args in adb_calls)
    assert [argv[-2:] for argv in run_calls] == [["dumpsys", "desktopmode"], ["dumpsys", "display"]]

    obs = report["observations"]
    assert obs["source"] == "dumpsys_display_flags"
    assert obs["desktopmode_service"] == "absent"
    assert obs["dex_classification"] == "active_wireless_dex_display_flag"
    assert obs["recognized_shape"] == "dumpsys_display_flag_wireless_dex_display"
    assert obs["confirmed_display_id"] == 6
    assert [d["id"] for d in obs["displays"]] == [0, 6]
    assert obs["display_flag_evidence"]["outcome"] == "matched"
    assert obs["display_flag_evidence"]["flagged_displays"] == [
        {"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]}
    ]


def test_s25_ultra_api37_pc_attach_launches_scrcpy_and_rechecks_display(pc_env, monkeypatch):
    _install_absent_service_device(monkeypatch, api="37", display_dump=DISPLAYS_WIRELESS_DEX)
    starts = []
    process = SimpleNamespace(pid=707, poll=lambda: None)
    monkeypatch.setattr(pc.subprocess, "Popen", lambda argv, **kw: starts.append((argv, kw)) or process)

    report = pc.attach("SERIAL-S25U", 6, yes=True)

    assert report["status"] == "process_started"
    assert report["display_id"] == 6
    assert report["display_ownership"] == "external_user_session"
    assert report["display_evidence"] == "samsung_display_flags_wireless_dex"
    assert report["healthy_streaming"] == "not_verified"
    assert report["observations"]["confirmed_display_id"] == 6
    assert len(starts) == 1
    assert starts[0][0][:4] == ["chosen-scrcpy", "-s", "SERIAL-S25U", "--display-id=6"]
    assert starts[0][1]["env"]["ADB"] == "chosen-adb"


def test_s25_ultra_cli_pc_probe_and_pc_attach_json_exit_zero(pc_env, monkeypatch):
    _install_absent_service_device(monkeypatch, api="37", display_dump=DISPLAYS_WIRELESS_DEX)
    process = SimpleNamespace(pid=808, poll=lambda: None)
    monkeypatch.setattr(pc.subprocess, "Popen", lambda argv, **kw: process)

    cli = CliRunner()
    probe_res = cli.invoke(app, ["dex", "pc-probe", "-s", "SERIAL-S25U", "--yes", "--json"])
    assert probe_res.exit_code == 0 and probe_res.stderr == ""
    probe_payload = json.loads(probe_res.stdout)
    assert probe_payload["status"] == "observed"
    assert probe_payload["confirmed_display_id"] == 6
    assert probe_payload["evidence_source"] == "dumpsys_display_flags"

    attach_res = cli.invoke(app, ["dex", "pc-attach", "-s", "SERIAL-S25U", "--display", "6", "--yes", "--json"])
    assert attach_res.exit_code == 0 and attach_res.stderr == ""
    attach_payload = json.loads(attach_res.stdout)
    assert attach_payload["status"] == "process_started"
    assert attach_payload["display_id"] == 6
    assert attach_payload["display_evidence"] == "samsung_display_flags_wireless_dex"


# --- Galaxy Tab S8 (Android 16 / One UI 8, API 36) ------------------------------


def test_tab_s8_api36_wireless_dex_dynamic_display_id_probes_and_attaches(pc_env, monkeypatch):
    tab_built_in = display_block(
        0, "Built-in Screen", "FLAG_ALLOWED_TO_BE_DEFAULT_DISPLAY, FLAG_TRUSTED", size="real 2560 x 1600"
    )
    tab_receiver = display_block(11, "TEST-RECEIVER", EXTERNAL_DEX_FLAGS, group=2)
    _install_absent_service_device(monkeypatch, api="36", display_dump=dump(tab_built_in, tab_receiver))
    starts = []
    monkeypatch.setattr(
        pc.subprocess, "Popen", lambda argv, **kw: starts.append(argv) or SimpleNamespace(pid=909, poll=lambda: None)
    )

    probed = pc.runtime_probe("SERIAL-TABS8", yes=True)
    assert probed["api"] == 36
    assert probed["confirmed_display_id"] == 11

    attached = pc.attach("SERIAL-TABS8", 11, yes=True, view_only=True)
    assert attached["status"] == "process_started"
    assert attached["display_id"] == 11
    assert "--display-id=11" in starts[0]
    assert "--no-control" in starts[0]


def test_tab_s8_api36_own_screen_or_idle_is_refused_as_unknown_not_off(pc_env, monkeypatch):
    tab_only = dump(
        display_block(
            0, "Built-in Screen", "FLAG_ALLOWED_TO_BE_DEFAULT_DISPLAY, FLAG_TRUSTED", size="real 2560 x 1600"
        )
    )
    _install_absent_service_device(monkeypatch, api="36", display_dump=tab_only)

    with pytest.raises(pc.PcSessionError) as caught:
        pc.runtime_probe("SERIAL-TABS8", yes=True)

    msg = str(caught.value)
    assert "observed logical display IDs: 0" in msg
    assert "unknown" in msg.lower()
    assert "does not show that DeX is off" in msg
    assert "Next:" in msg
    assert getattr(caught.value, "failure_id", None) == "dexpc.helper_state_unrecognized"


# --- Galaxy Z Fold3 (Android 13 / API 33) ---------------------------------------


def test_fold3_api33_helper_path_stays_primary_and_scrubs_mac_without_dumpsys(pc_env, monkeypatch):
    helper_payload = {
        "event": "probe",
        "config_builder": True,
        "wifi_state": 2,
        "dex_enabled": 4,
        "dex_display_type": 102,
        "displays": [
            {"id": 0, "type": 1, "unique_id": "local:4630947232161729154"},
            {"id": 1, "type": 1, "unique_id": "local:4630947232161729155"},
            {"id": 2, "type": 5, "unique_id": "virtual:android,1000,Desktop,0"},
            {"id": 10, "type": 3, "unique_id": "wifi:aa:bb:cc:dd:ee:ff"},
        ],
        "methods": [],
    }

    def fake_adb(adb, serial, args):
        if args == ["shell", "getprop", "ro.product.manufacturer"]:
            return "samsung"
        if args == ["shell", "getprop", "ro.build.version.sdk"]:
            return "33"
        if args[:1] == ["push"] or args[:2] == ["shell", "rm"]:
            return ""
        if "app_process" in args:
            return json.dumps(helper_payload)
        raise AssertionError(f"Unexpected _adb call: {args!r}")

    monkeypatch.setattr(pc, "_adb", fake_adb)
    monkeypatch.setattr(pc, "_run_process", forbid)

    probed = pc.runtime_probe("SERIAL-FOLD3", yes=True)
    assert probed["api"] == 33
    assert probed["evidence_source"] == "samsung_api_helper"
    assert "aa:bb:cc" not in json.dumps(probed).lower()
    assert probed["observations"]["displays"][3]["unique_id"] == "wifi:<hardware-address>"


@pytest.mark.parametrize(
    "desktop_outcome",
    [
        (0, ACTIVE_REAL, ""),
        (0, IDLE_REAL, ""),
        (1, "", "Permission Denial: dumpsys desktopmode"),
        (1, "", "error: closed"),
        (
            0,
            "\n".join(
                ["DesktopModeService (dumpsys desktopmode):"]
                + [f"  log {i}" for i in range(6)]
                + [f"  earlier: {ABSENT_MESSAGE}"]
            ),
            "",
        ),
    ],
)
def test_service_present_or_denied_never_falls_back_to_display_flags(pc_env, monkeypatch, desktop_outcome):
    _install_absent_service_device(
        monkeypatch,
        api="33",
        display_dump=DISPLAYS_WIRELESS_DEX,
        desktop_outcome=desktop_outcome,
    )

    with pytest.raises(pc.PcSessionError) as caught:
        pc.runtime_probe("SERIAL-FOLD3", yes=True)

    assert "display flags" not in str(caught.value).lower()
    assert getattr(caught.value, "failure_id", None) == "dexpc.helper_state_unrecognized"


# --- strict refusals on absent desktopmode service ------------------------------


@pytest.mark.parametrize(
    ("name", "display_dump", "expected_fragments"),
    [
        (
            "idle_only_built_in",
            DISPLAYS_IDLE_ONLY_BUILT_IN,
            ["observed logical display IDs: 0", "does not show that DeX is off", "Next:"],
        ),
        (
            "generic_external_never_counts_as_dex",
            DISPLAYS_NO_FLAGS,
            ["observed logical display IDs: 0, 6", "generic external or virtual display does not count as DeX", "Next:"],
        ),
        (
            "generic_virtual_never_counts_as_dex",
            dump(BUILT_IN, display_block(8, "scrcpy", "FLAG_TRUSTED, FLAG_OWN_CONTENT_ONLY")),
            ["observed logical display IDs: 0, 8", "does not show that DeX is off", "Next:"],
        ),
        (
            "two_flagged_displays_ambiguous",
            dump(BUILT_IN, RECEIVER, SECOND_RECEIVER),
            ["ambiguous", "displays 6, 7", "Next:"],
        ),
        (
            "primary_display_flagged_contradictory",
            dump(
                display_block(0, "Built-in Screen", f"FLAG_ALLOWED_TO_BE_DEFAULT_DISPLAY, {EXTERNAL_DEX_FLAGS}"),
                PLAIN_EXTERNAL,
            ),
            ["contradictory", "logical display 0", "Next:"],
        ),
        (
            "wireless_flag_without_hosting",
            dump(BUILT_IN, display_block(6, "TEST-RECEIVER", f"FLAG_TRUSTED, {WIRELESS_DEX}, FLAG_WIFI_DISPLAY")),
            ["without FLAG_EXTERNAL_DEX_HOSTING", "Next:"],
        ),
        (
            "other_hosting_display_ambiguous",
            dump(BUILT_IN, RECEIVER, display_block(7, "Other", f"FLAG_TRUSTED, {EXTERNAL_HOSTING}")),
            ["ambiguous", "Logical display 7 also carries FLAG_EXTERNAL_DEX_HOSTING", "Next:"],
        ),
        (
            "external_hosting_only_unobserved_wired",
            dump(BUILT_IN, display_block(6, "Wired Monitor", f"FLAG_TRUSTED, {EXTERNAL_HOSTING}")),
            ["without FLAG_WIRELESS_DEX_DISPLAY", "wired DeX", "Next:"],
        ),
        (
            "unreadable_dumpsys_display",
            "Display Devices: unrecognizable output",
            ["'dumpsys display' could not be read", "does not show that DeX is off", "Next:"],
        ),
    ],
)
def test_absent_service_refusals_explain_what_was_seen_and_what_to_do_next(
    pc_env, monkeypatch, name, display_dump, expected_fragments
):
    _install_absent_service_device(monkeypatch, api="37", display_dump=display_dump)
    monkeypatch.setattr(pc.subprocess, "Popen", forbid)

    with pytest.raises(pc.PcSessionError) as caught:
        pc.runtime_probe("SERIAL-S25U", yes=True)

    message = str(caught.value)
    for fragment in expected_fragments:
        assert fragment in message, f"{name}: missing {fragment!r} in {message!r}"
    assert "dex is inactive" not in message.lower()

    # pc-attach also refuses without launching scrcpy.
    with pytest.raises(pc.PcSessionError):
        pc.attach("SERIAL-S25U", 6, yes=True)


def test_absent_service_cli_refusal_exits_one_with_failure_guide(pc_env, monkeypatch):
    _install_absent_service_device(monkeypatch, api="37", display_dump=dump(BUILT_IN, RECEIVER, SECOND_RECEIVER))

    result = CliRunner().invoke(app, ["dex", "pc-probe", "-s", "SERIAL-S25U", "--yes", "--json"])
    assert result.exit_code == 1 and result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["status"] == "refused"
    assert "displays 6, 7" in payload["error"]
    assert payload["failure"]["id"] == "dexpc.helper_state_unrecognized"


# --- pc-attach display-flag selection and mixed/contradictory guards ------------


def test_attach_refuses_wrong_display_id_and_names_the_flagged_display(pc_env, monkeypatch):
    _install_absent_service_device(monkeypatch, api="37", display_dump=dump(BUILT_IN, RECEIVER, PLAIN_EXTERNAL))
    monkeypatch.setattr(pc.subprocess, "Popen", forbid)

    with pytest.raises(pc.PcSessionError) as caught:
        pc.attach("SERIAL-S25U", 7, yes=True)

    msg = str(caught.value)
    assert "active Samsung" in msg
    assert "identified logical display 6, not 7" in msg
    assert "--display 6" in msg
    assert getattr(caught.value, "failure_id", None) == "dexpc.attach_display_unrecognized"


@pytest.mark.parametrize(
    "observed",
    [
        # Service state answered inactive: display flags on the same payload must NOT win.
        {
            "api": 37,
            "observations": {
                "dex_enabled": 2,
                "dex_display_type": 0,
                "source": "dumpsys_display_flags",
                "desktopmode_service": "absent",
                "displays": [
                    {"id": 0, "type": 1, "flags": ["FLAG_TRUSTED"]},
                    {"id": 6, "type": 3, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
                ],
            },
        },
        # Out-of-range API 38 refused.
        {
            "api": 38,
            "observations": {
                "source": "dumpsys_display_flags",
                "desktopmode_service": "absent",
                "displays": [
                    {"id": 0, "flags": ["FLAG_TRUSTED"]},
                    {"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
                ],
            },
        },
        # Contradictory confirmed_display_id vs actual flagged display.
        {
            "api": 37,
            "observations": {
                "source": "dumpsys_display_flags",
                "desktopmode_service": "absent",
                "confirmed_display_id": 9,
                "displays": [
                    {"id": 0, "flags": ["FLAG_TRUSTED"]},
                    {"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
                ],
            },
        },
        # Two flagged displays passed directly into _attach_display_evidence.
        {
            "api": 37,
            "observations": {
                "source": "dumpsys_display_flags",
                "desktopmode_service": "absent",
                "displays": [
                    {"id": 0, "flags": ["FLAG_TRUSTED"]},
                    {"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
                    {"id": 7, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
                ],
            },
        },
        # Missing display 0 in malformed list.
        {
            "api": 37,
            "observations": {
                "source": "dumpsys_display_flags",
                "desktopmode_service": "absent",
                "displays": [{"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]}],
            },
        },
    ],
)
def test_attach_display_evidence_rejects_mixed_contradictory_or_out_of_range_states(observed):
    assert pc._attach_display_evidence(observed, 6) is None


# --- pre-launch re-check when display IDs change across connections -------------


def test_attach_rechecks_display_right_before_launch_and_refuses_if_id_changed(pc_env, monkeypatch):
    identity, _ = pc_env
    binding = _binding(identity)
    first = {
        "api": 37,
        "identity_binding": binding,
        "observations": {
            "source": "dumpsys_display_flags",
            "desktopmode_service": "absent",
            "confirmed_display_id": 6,
            "displays": [
                {"id": 0, "flags": ["FLAG_TRUSTED"]},
                {"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
            ],
        },
    }
    second = {
        "api": 37,
        "identity_binding": binding,
        "observations": {
            "source": "dumpsys_display_flags",
            "desktopmode_service": "absent",
            "confirmed_display_id": 9,
            "displays": [
                {"id": 0, "flags": ["FLAG_TRUSTED"]},
                {"id": 9, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
            ],
        },
    }
    probes = iter([first, second])
    monkeypatch.setattr(pc, "runtime_probe", lambda *a, **k: next(probes))
    monkeypatch.setattr(pc.subprocess, "Popen", forbid)

    with pytest.raises(pc.PcSessionError) as caught:
        pc.attach("SERIAL-S25U", 6, yes=True)

    msg = str(caught.value)
    assert "Display 6 changed before launch" in msg
    assert "identified logical display 9, not 6" in msg
    assert "--display 9" in msg
    assert getattr(caught.value, "failure_id", None) == "dexpc.attach_display_unrecognized"


def test_attach_rechecks_api33_compositor_right_before_launch(pc_env, monkeypatch):
    identity, _ = pc_env
    binding = _binding(identity)
    first = {
        "api": 33,
        "identity_binding": binding,
        "observations": {
            "dex_enabled": 4,
            "dex_display_type": 102,
            "wifi_state": 2,
            "displays": [
                {"id": 0, "type": 1},
                {"id": 2, "type": 5, "unique_id": "virtual:android,1000,Desktop,0"},
                {"id": 10, "type": 3},
            ],
        },
    }
    second = {
        "api": 33,
        "identity_binding": binding,
        "observations": {
            "dex_enabled": 4,
            "dex_display_type": 102,
            "wifi_state": 2,
            "displays": [
                {"id": 0, "type": 1},
                {"id": 4, "type": 5, "unique_id": "virtual:android,1000,Desktop,1"},
                {"id": 12, "type": 3},
            ],
        },
    }
    probes = iter([first, second])
    monkeypatch.setattr(pc, "runtime_probe", lambda *a, **k: next(probes))
    monkeypatch.setattr(pc.subprocess, "Popen", forbid)

    with pytest.raises(pc.PcSessionError) as caught:
        pc.attach("SERIAL-FOLD3", 2, yes=True)

    assert "Display 2 changed before launch" in str(caught.value)
    assert getattr(caught.value, "failure_id", None) == "dexpc.attach_display_unrecognized"


def test_attach_recheck_refuses_if_device_identity_changes_before_launch(pc_env, monkeypatch):
    identity, _ = pc_env
    other = pc.dev_options.DeviceIdentity("other-phone", "other-build", 0)
    obs = {
        "source": "dumpsys_display_flags",
        "desktopmode_service": "absent",
        "confirmed_display_id": 6,
        "displays": [
            {"id": 0, "flags": ["FLAG_TRUSTED"]},
            {"id": 6, "flags": [WIRELESS_DEX, EXTERNAL_HOSTING]},
        ],
    }
    probes = iter(
        [
            {"api": 37, "identity_binding": _binding(identity), "observations": obs},
            {"api": 37, "identity_binding": _binding(other), "observations": obs},
        ]
    )
    monkeypatch.setattr(pc, "runtime_probe", lambda *a, **k: next(probes))
    monkeypatch.setattr(pc.subprocess, "Popen", forbid)

    with pytest.raises(pc.PcSessionError) as caught:
        pc.attach("SERIAL-S25U", 6, yes=True)

    assert getattr(caught.value, "failure_id", None) == "dexpc.identity_mismatch"


@pytest.mark.parametrize(("reads_before_switch", "launches"), [(99, True), *((n, False) for n in range(1, 8))])
def test_attach_never_launches_after_the_android_user_changes(pc_env, monkeypatch, reads_before_switch, launches):
    identity, _ = pc_env
    other_user = pc.dev_options.DeviceIdentity(identity.ro_serialno, identity.build_fingerprint, 10)
    _install_absent_service_device(monkeypatch, api="37", display_dump=DISPLAYS_WIRELESS_DEX)
    reads: list[int] = []

    def read_identity(*args):
        reads.append(1)
        return identity if len(reads) <= reads_before_switch else other_user

    started: list[list[str]] = []
    monkeypatch.setattr(pc.dev_options, "_read_identity", read_identity)
    monkeypatch.setattr(pc.subprocess, "Popen", lambda argv, **k: started.append(argv) or SimpleNamespace(pid=1, poll=lambda: None))
    if launches:
        pc.attach("SERIAL-S25U", 6, yes=True)
        assert started and len(reads) == 8
        return
    with pytest.raises(pc.PcSessionError) as caught:
        pc.attach("SERIAL-S25U", 6, yes=True)
    assert getattr(caught.value, "failure_id", None) == "dexpc.identity_mismatch"
    assert not started


# --- MAC-style hardware address redaction ---------------------------------------


def test_display_flag_probe_and_attach_withhold_mac_addresses(pc_env, monkeypatch):
    mac_receiver = display_block(6, "wifi:desktop:de:ad:be:ef:01:23", EXTERNAL_DEX_FLAGS, group=2)
    _install_absent_service_device(monkeypatch, api="37", display_dump=dump(BUILT_IN, mac_receiver))
    monkeypatch.setattr(
        pc.subprocess, "Popen", lambda argv, **kw: SimpleNamespace(pid=555, poll=lambda: None)
    )

    probed = pc.runtime_probe("SERIAL-S25U", yes=True)
    probed_text = json.dumps(probed).lower()
    assert "de:ad:be" not in probed_text
    assert probed["observations"]["displays"][1]["name"] == "wifi:desktop:<hardware-address>"

    attached = pc.attach("SERIAL-S25U", 6, yes=True)
    attached_text = json.dumps(attached).lower()
    assert "de:ad:be" not in attached_text
