"""A flow that stopped on a locked phone says so, and is never blamed on the setting being tried."""

# ruff: noqa: F811  (pytest fixtures are imported by name)

from __future__ import annotations

import json
from pathlib import Path

import pytest

from adapt_adb import cli_flow, screen_lock
from adapt_adb.flow import run_steps
from tests.test_app_compat import WAITING, isolated, world  # noqa: F401  (fixtures)
from tests.test_flow_matrix import matrix  # noqa: F401  (fixture)

REAL_PHONE_STATE = screen_lock.phone_state  # tests/conftest.py replaces it during each test


def policy(showing="false", occluded="false"):
    return f"    KeyguardServiceDelegate\n      showing={showing}\n      showingAndNotOccluded=true\n      occluded={occluded}\n"


def power(state="Awake", repeat="mWakefulness=1\n"):
    return f"Power Manager State:\n  mWakefulness={state}\n{repeat}"


@pytest.mark.parametrize("window, wake, expected", [
    (policy(), power(), None),
    (policy("true"), power(), "locked"),
    (policy("true"), power("Asleep"), "locked"),
    (policy("true", occluded="true"), power(), None),
    (policy(), power("Asleep"), "screen_off"),
    (policy(), power("Dozing", ""), "screen_off"),
    ("", power(), None),
    ("", "", None),
    ("  showing=true is not a field", power(), None),
])
def test_the_lock_is_read_from_the_phones_own_words(window, wake, expected):
    assert screen_lock.parse_lock(window, wake) == expected


def test_an_unreadable_phone_gives_no_state(monkeypatch):
    def refuse(*_args, **_options):
        raise OSError("gone")

    monkeypatch.setattr(screen_lock, "_guard_and_run", refuse)
    assert REAL_PHONE_STATE(Path("adb"), "SERIAL") is None
    monkeypatch.setattr(screen_lock, "_guard_and_run", lambda *a, **k: {"status": "observed", "stdout": policy("true").replace("\n", "\r\n")})
    assert REAL_PHONE_STATE(Path("adb"), "SERIAL") == "locked"


def test_only_a_failed_run_asks_and_its_own_reason_is_kept(monkeypatch):
    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: "locked")
    passed = {"status": "passed", "reason": None}
    assert screen_lock.explain(passed, Path("adb"), "SERIAL") is passed
    found = screen_lock.explain({"status": "failed", "reason": "Step 2 was not met."}, Path("adb"), "SERIAL")
    assert found == {"status": "failed", "phone_state": "locked", "reason": f"{screen_lock.REASONS['locked']} Step 2 was not met."}


def test_flow_run_says_that_the_phone_is_locked(monkeypatch, tmp_path):
    file = tmp_path / "a.flow.json"
    file.write_text(json.dumps({"schema": "adapt.flow/1", "name": "A", "package": "com.example.app", "steps": [
        {"tool": "app_launch", "args": {"package": "com.example.app"}}]}), encoding="utf-8")
    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: "locked")
    monkeypatch.setattr(cli_flow, "run_steps", lambda steps, call, **options: run_steps(
        steps, lambda tool, args: {"error": "x", "message": "No."}, **options))
    monkeypatch.setattr(cli_flow._mcp_tools(), "resolve_adb", lambda: Path("adb"))
    result = cli_flow.execute_flow(file, devices=["SERIAL"], yes=True)["results"][0]
    assert result["phone_state"] == "locked" and result["reason"] == f"{screen_lock.REASONS['locked']} No."


def test_a_lock_during_the_second_run_is_not_blamed_on_the_change(monkeypatch, world):
    world.fails = True
    assert world.trial()["status"] == "failed"
    world.seen.clear()
    world.snap = world.snap.with_name("second.json")
    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: "locked")
    report = world.trial()
    assert (report["status"], report["exit_code"], report["differences"]) == ("inconclusive", 2, [])
    assert report["restore"] == {"status": "restored"} and "When the second run stopped, the phone was locked." in report["gaps"]
    world.seen.clear()
    world.snap = world.snap.with_name("third.json")
    assert "at step 3 (Save), the phone was locked. Override removed again." in world.text(WAITING, "--yes")


def test_a_locked_phone_does_not_count_against_a_value(monkeypatch, matrix):
    matrix.fails_at = lambda state: state["font"] == "2.0"
    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: "screen_off")
    report = matrix.report()
    assert (report["status"], report["exit_code"], report["restore"]) == ("inconclusive", 2, {"status": "restored"})
    assert any("font-size 2.0 stopped, the phone's screen was off" in gap for gap in report["gaps"])
    matrix.seen.clear()
    matrix.snap = matrix.snap.with_name("second.json")
    assert "font-size 2.0: failed at step 2 (Submit), the phone's screen was off" in matrix.invoke().stdout


def test_a_real_failure_beside_a_locked_one_still_fails(monkeypatch, matrix):
    matrix.fails_at = lambda state: state["font"] in {"1.0", "2.0"}
    states = iter([None, "locked"])
    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: next(states))
    report = matrix.report()
    assert report["status"] == "failed" and "did not pass at 1 of " in report["reason"]


def test_run_steps_says_so_to_an_agent(monkeypatch):
    pytest.importorskip("mcp")
    from adapt_adb.mcp import steps as mcp_steps

    monkeypatch.setattr(mcp_steps.agent_tools, "_target", lambda device: (Path("adb"), "SERIAL"))
    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: "locked")
    step = {"tool": "key", "args": {"key": "BACK"}, "expect": {"text": "Next"}}
    answers = {"key": {"ok": True}, "ui_wait": {"ok": True, "met": False}}
    found = mcp_steps.tool_run_steps("SERIAL", [step], 30, lambda tool, args: answers[tool])
    assert found["error"] == "step_failed" and screen_lock.REASONS["locked"] in found["message"]
