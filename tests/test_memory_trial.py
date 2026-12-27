"""Memory trials against made-up Android responses, without ADB."""

import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import memory_trial
from adapt_adb.cli import app

PKG = "com.example.app"
SET = "am memory-limiter manual -u 10123 128MB"
RESET = "am memory-limiter manual -u 10123 none"
SYNC = "am memory-limiter sync"
STATUS = "am memory-limiter status"
EXITS = f"dumpsys activity exit-info {PKG}"
EMPTY_EXITS = ("ACTIVITY MANAGER PROCESS EXIT INFO (dumpsys activity exit-info)\n"
               "Last Timestamp of Persistence Into Persistent Storage: 2026-12-20 10:11:12.345")
LIMITER = "Memory limiter\nenabled limits=true killing=true ignored=none\nvisible: memHigh=900MB memMax=1000MB swapMax=500MB"
MEMINFO = f"** MEMINFO in pid 42 [{PKG}] **\n Memory Budget\n  Current Usage: 102400 204800\n Usage Breakdown"


def exit_record(reason, uid=10123):
    return (f"{EMPTY_EXITS}\n  package: {PKG}\n    Historical Process Exit for uid={uid}\n        ApplicationExitInfo #0:\n"
            f"          timestamp=2026-12-20 10:11:22.345 pid=42 realUid={uid} packageUid={uid} definingUid={uid} user=0\n"
            f"          process={PKG} reason={reason} subreason=0 (UNKNOWN) status=0\n"
            "          importance=100 pss=0 rss=0 description=x state=empty trace=null")


class Phone:
    adb = Path("adb")

    def __init__(self, flow):
        self.flow = flow
        self.calls = []
        self.answers = {"am get-current-user": "0", "getprop ro.build.version.sdk": "37", "getprop ro.serialno": "SERIAL",
                        "getprop ro.build.fingerprint": "example/build", f"pm list packages -U --user 0 {PKG}": f"package:{PKG} uid:10123",
                        f"pm list packages -3 --user 0 {PKG}": f"package:{PKG}", "pm list packages -U --uid 10123": f"package:{PKG} uid:10123",
                        STATUS: LIMITER, f"dumpsys meminfo {PKG}": MEMINFO, EXITS: EMPTY_EXITS, SET: "", RESET: "", SYNC: ""}
        self.outcomes = ["passed", "passed"]
        self.cgroup = {}

    def query(self, args):
        assert args[0] == "shell"
        if args[1] == "cat":
            answers = self.cgroup.get(args[2].rpartition("/")[2])
            return {"status": "observed", "text": answers.pop(0)} if answers else {"status": "failed", "text": None}
        self.calls.append(" ".join(args[1:]))
        answer = self.answers[self.calls[-1]]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}

    def run_flow(self, adb, serial, package, steps):
        assert (adb, serial, package) == (self.adb, "SERIAL", PKG)
        assert steps[0]["tool"] == "app_launch"
        self.calls.append("flow")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return {"status": outcome}

    def invoke(self, *extra, limit="128", package=PKG):
        return CliRunner().invoke(app, ["app", "memory-trial", "-s", "SERIAL", "--package", package, "--flow", str(self.flow),
                                        "--limit", limit, "--json", *extra])


@pytest.fixture
def phone(monkeypatch, tmp_path):
    flow = tmp_path / "memory.flow.json"
    flow.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Open", "package": PKG,
                                "steps": [{"tool": "app_launch", "args": {"package": PKG}}]}), encoding="utf-8")
    phone = Phone(flow)
    monkeypatch.setattr(memory_trial.dev, "Session", lambda serial: phone)
    monkeypatch.setattr(memory_trial.trial_run, "reserve", lambda identity, **kwargs: nullcontext())
    monkeypatch.setattr(memory_trial.rapid, "_run_once", phone.run_flow)
    return phone


def test_preview_and_invalid_options_never_open_a_session(phone, monkeypatch):
    def no_session(*_):
        pytest.fail("preview contacted a phone")

    monkeypatch.setattr(memory_trial.dev, "Session", no_session)
    result = phone.invoke()
    assert result.exit_code == 0 and json.loads(result.stdout)["mutations"] == []
    assert json.loads(result.stdout)["device_access"] is False
    assert phone.invoke("--yes", limit="127").exit_code == 2
    assert phone.invoke("--yes", limit="16385").exit_code == 2
    assert phone.invoke("--yes", package="com.example.other").exit_code == 2


def test_runs_twice_warns_before_flow_and_removes_limit(phone):
    report = memory_trial.memory_trial("SERIAL", PKG, phone.flow, 128, warn=lambda message: phone.calls.append(message))
    assert report["status"] == "passed" and report["restore"] == "sent_and_accepted"
    assert "already uses more" in report["warning"]
    assert phone.calls.index(report["warning"]) < phone.calls.index("flow")
    assert phone.calls[-6:] == [SET, SYNC, "flow", RESET, SYNC, EXITS]


MB = 1024 * 1024


@pytest.mark.parametrize(("limits", "hits", "status", "words"), [
    ([128 * MB, 128 * MB, 1000 * MB], (4, 4), "passed", "never reached"),
    ([128 * MB, 128 * MB, 1000 * MB], (4, 9), "passed", "slowed it down"),
    ([128 * MB, 1000 * MB, 1000 * MB], (4, 4), "not_tried", "proves nothing"),
    ([1000 * MB, 1000 * MB], (4, 4), "not_tried", "another limit"),
])
def test_the_kernel_record_shows_whether_the_limit_was_real(phone, limits, hits, status, words):
    phone.cgroup = {"memory.max": [str(value) for value in limits], "memory.events": [f"low 0\nhigh {n}\nmax 0" for n in hits]}
    report = json.loads(phone.invoke("--yes").stdout)
    assert report["status"] == status and words in report["summary"] and report["restore"] == "confirmed"


@pytest.mark.parametrize(("command", "answer"), [
    ("getprop ro.build.version.sdk", "36"),
    (STATUS, LIMITER.replace("killing=true", "killing=false")),
    (STATUS, LIMITER.replace("ignored=none", "ignored=all")),
    (STATUS, "Unrecognized output"),
    (f"pm list packages -3 --user 0 {PKG}", f"package:{PKG}.other"),
    ("pm list packages -U --uid 10123", f"package:{PKG} uid:10123\npackage:com.example.other uid:10123"),
])
def test_refuses_before_running_or_writing(phone, command, answer):
    phone.answers[command] = answer
    result = phone.invoke("--yes")
    assert result.exit_code == 2 and json.loads(result.stdout)["mutations"] == []
    assert not {"flow", SET, RESET, SYNC}.intersection(phone.calls)


def test_limit_must_be_strictly_below_on_screen_limit(phone):
    assert phone.invoke("--yes", limit="1000").exit_code == 2
    assert "flow" not in phone.calls


def test_failed_baseline_never_sets_limit(phone):
    phone.outcomes[0] = "failed"
    result = phone.invoke("--yes")
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "not_tried"
    assert phone.calls.count("flow") == 1 and not {SET, RESET, SYNC}.intersection(phone.calls)


@pytest.mark.parametrize(("before", "after", "status", "memory_limited"), [
    (EMPTY_EXITS, exit_record("17 (MEMORY LIMITER)"), "over_limit", True),
    (EMPTY_EXITS, exit_record("4 (APP CRASH(EXCEPTION))"), "failed", False),
    (EMPTY_EXITS, "Unrecognized output", "failed", None),
    (EMPTY_EXITS, exit_record("17 (MEMORY LIMITER)", 110123), "failed", None),
    (exit_record("17 (MEMORY LIMITER)"), exit_record("17 (MEMORY LIMITER)"), "failed", None),
])
def test_exit_reason_must_be_new_and_known(phone, before, after, status, memory_limited):
    phone.answers[EXITS] = [before, after]
    phone.outcomes[1] = "failed"
    result = phone.invoke("--yes")
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == status and report["last_exit"]["memory_limited"] is memory_limited


def test_restore_after_cancelled_flow_and_retry_after_cancelled_cleanup(phone):
    phone.outcomes[1] = KeyboardInterrupt()
    phone.answers[RESET] = [KeyboardInterrupt(), ""]
    result = phone.invoke("--yes")
    assert result.exit_code == 130 and json.loads(result.stdout)["restore"] == "sent_and_accepted"
    assert phone.calls[-4:] == [RESET, SYNC, RESET, SYNC]


def test_cleanup_after_apply_error_reports_instructions_if_restore_fails(phone):
    phone.answers[SET] = RuntimeError("Unexpected write error")
    phone.answers[RESET] = "Unknown command: manual"
    result = phone.invoke("--yes")
    report = json.loads(result.stdout)
    assert result.exit_code == 1 and report["status"] == "not_restored"
    assert phone.calls[-6:] == [RESET, SYNC] * 3
    assert "Restarting the phone" in report["summary"]
    assert all(word in report["recovery_commands"][0] for word in ("adb", "SERIAL", "memory-limiter", "manual", "10123", "none"))


def test_memory_writes_reject_other_shapes(phone):
    for args in [("ignore", "10123"), ("manual", "-u", "10123", "128"), ("manual", "-u", "10123;", "128MB"), ("sync", "extra")]:
        with pytest.raises(memory_trial.dev.DevelopmentError):
            memory_trial._change(phone, *args)
    assert phone.calls == []
