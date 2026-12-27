"""`adapt app memory-limit`, `adapt app links` and the security notice, against synthetic phone output."""

import json

import pytest
from typer.testing import CliRunner

from adapt_adb import app_checks, device_state, patch_notices
from adapt_adb.cli import app

PKG = "com.example.app"
LIMITER = """Memory limiter
  enabled                  limits=true              killing=true             ignored=none
  visible:                 memHigh=900MB            memMax=1000MB           swapMax=500MB
  not-visible:             memHigh=450MB            memMax=500MB            swapMax=500MB
  active=3                 uid-started=8
"""
MEMINFO = f"""** MEMINFO in pid 42 [{PKG}] **
        TOTAL   312989   210716
 Memory Budget
                        Process(KB)       Package(KB)
                        -----------       -----------
  Current Usage:             102400            204800
  Limit:                       none           1024000
  Limit Source:                none     MemoryLimiter
  Peak Usage:                266044            307200

  Usage Breakdown
    Anonymous:               113460            113460
"""
LINKS = f"""  {PKG}:
    ID: 00000000-0000-0000-0000-000000000000
    Signatures: [AA:BB]
    Domain verification state:
      good.example.com: verified
      *.wild.example.com: system_configured
      failed.example.com: 1024
      new.example.com: none
      chosen.example.com: legacy_failure
      odd.example.com: brand_new_state
    User 0:
      Verification link handling allowed: true
      Selection state:
        Enabled:
          chosen.example.com
        Disabled:
          good.example.com
          failed.example.com
"""


class Phone:
    def __init__(self, **answers):
        self.calls = []
        self.answers = {"am get-current-user": "0", "getprop ro.build.version.sdk": "37",
                        f"pm list packages -U --user 0 {PKG}": f"package:{PKG} uid:10123",
                        "am memory-limiter status": LIMITER, f"dumpsys meminfo {PKG}": MEMINFO,
                        f"dumpsys activity exit-info {PKG}": "", f"pm get-app-links --user cur {PKG}": LINKS, **answers}

    def query(self, args, *, log_data=False):
        assert args[0] == "shell"
        self.calls.append(" ".join(args[1:]))
        answer = self.answers[self.calls[-1]]
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer.strip()}


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()
    monkeypatch.setattr(app_checks.dev, "Session", lambda serial: fake)
    return fake


def run(*args):
    result = CliRunner().invoke(app, ["app", *args, "-s", "SERIAL", "--package", PKG, "--json"])
    return result.exit_code, json.loads(result.stdout)


def test_memory_limit_reports_both_limits_and_the_whole_apps_use(phone):
    code, report = run("memory-limit")
    assert code == 0 and report["status"] == "limited" and report["exempt"] is False
    assert report["limits"]["on_screen"] == {"slowed_above_mb": 900, "closed_above_mb": 1000, "swap_max_mb": 500}
    assert report["limits"]["in_background"]["closed_above_mb"] == 500
    assert report["usage"] == {"used_kb": 204800, "limit_kb": 1024000, "peak_kb": 307200}
    assert "1000 MB while it is on screen and 500 MB in the background" in report["summary"]
    assert "200 MB now, 300 MB at its highest" in report["summary"]
    assert not any(word in call for call in phone.calls for word in ("manual", "ignore ", "write-", "set-"))


@pytest.mark.parametrize(("answer", "status", "code"), [
    (LIMITER.replace("killing=true", "killing=false"), "not_enforced", 0),
    (LIMITER.replace("ignored=none", "ignored=all"), "exempt", 0),
    (LIMITER.replace("ignored=none", "ignored=[10123]"), "exempt", 0),
    (LIMITER.replace("ignored=none", "ignored=[101234]"), "limited", 0),
    ("something new", "unknown", 2),
    (LIMITER.replace("memMax", "memTop"), "unknown", 2),
])
def test_memory_limit_never_guesses(phone, answer, status, code):
    phone.answers["am memory-limiter status"] = answer
    assert (run("memory-limit")[0], run("memory-limit")[1]["status"]) == (code, status)


def test_memory_limit_on_older_android_and_when_the_app_is_closed(phone):
    phone.answers[f"dumpsys meminfo {PKG}"] = f"No process found for: {PKG}"
    assert run("memory-limit")[1]["running"] is False
    phone.answers["getprop ro.build.version.sdk"], phone.calls = "36", []
    code, report = run("memory-limit")
    assert code == 0 and report["status"] == "not_available" and "am memory-limiter status" not in phone.calls


@pytest.mark.parametrize(("reason", "expected"), [("17 (MEMORY LIMITER)", "over_memory_limit"), ("4 (APP CRASH(EXCEPTION))", "other_reason")])
def test_memory_limit_says_whether_the_last_exit_was_the_limit(phone, reason, expected):
    phone.answers[f"dumpsys activity exit-info {PKG}"] = (
        f"  package: {PKG}\n    Historical Process Exit for uid=10123\n        ApplicationExitInfo #0:\n"
        f"          timestamp=2026-12-20 10:11:12.345 pid=42 realUid=10123 packageUid=10123 definingUid=10123 user=0\n"
        f"          process={PKG} reason={reason} subreason=0 (UNKNOWN) status=0\n"
        "          importance=100 pss=0 rss=0 description=x state=empty trace=null\n")
    last = run("memory-limit")[1]["last_exit"]
    assert last["status"] == expected and last["at"] == "12-20 10:11:12.345"


def test_links_explain_every_state(phone):
    code, report = run("links")
    opens = {row["domain"]: row["opens_in_app"] for row in report["domains"]}
    assert opens == {"good.example.com": True, "*.wild.example.com": True, "failed.example.com": False,
                     "new.example.com": False, "chosen.example.com": True, "odd.example.com": None}
    assert code == 1 and report["status"] == "some_open_elsewhere" and report["failure"]["id"] == "app.links_not_verified"
    assert "assetlinks.json" in next(row["why"] for row in report["domains"] if row["state"] == "1024")


def test_links_switched_off_by_the_user_win_over_verification(phone):
    phone.answers[f"pm get-app-links --user cur {PKG}"] = LINKS.replace("allowed: true", "allowed: false")
    assert not any(row["opens_in_app"] for row in run("links")[1]["domains"])


def test_links_without_domains_on_old_android_and_with_an_unknown_answer(phone):
    phone.answers[f"pm get-app-links --user cur {PKG}"] = ""
    assert run("links")[0] == 0 and run("links")[1]["status"] == "no_links"
    phone.answers[f"pm get-app-links --user cur {PKG}"] = "a new layout"
    assert run("links")[0] == 2
    phone.answers["getprop ro.build.version.sdk"] = "30"
    assert run("links")[1]["status"] == "not_available"


@pytest.mark.parametrize("command", ["links", "memory-limit"])
def test_a_missing_app_or_silent_phone_is_refused_with_a_guide(phone, command):
    phone.answers[f"pm list packages -U --user 0 {PKG}"] = ""
    code, report = run(command)
    assert code == 2 and "not installed" in report["error"] and report["failure"]["id"]
    phone.answers["am get-current-user"] = {"status": "timeout", "text": None}
    assert run(command)[1]["failure"]["id"] == "device.unanswered"


@pytest.mark.parametrize(("level", "status"), [("2026-11-04", "older_than_fix"), ("2026-11-05", "no_notice"),
                                               ("2026-12-05", "no_notice"), ("2026-13-40", "unknown"), (None, "unknown")])
def test_patch_notice_compares_dates_and_never_calls_a_phone_vulnerable(level, status):
    result = patch_notices.check(level)
    assert result["status"] == status and "vulnerable" not in json.dumps(result)


def test_detect_reports_a_root_kernel_and_an_older_patch_level():
    def seen(value):
        return {"status": "observed", "value": value}

    report = device_state.evaluate({"ro.build.version.security_patch": seen("2024-02-05"), "ro.boot.flash.locked": seen("1")},
                                   seen("2000"), {"status": "missing", "value": None}, seen("4.14.1-custom_KernelSU-x"))
    assert report["root"]["status"] == "root_kernel_observed" and report["root"]["kernel_marker"] == "KernelSU"
    assert report["bootloader"]["status"] == "locked" and report["security"]["notices"][0]["id"] == "CVE-2026-43499"
    text = device_state.render({"transport": "adb", **report})
    assert "KernelSU" in text and "2024-02-05" in text and "does not show that the phone is affected" in " ".join(text.split())
