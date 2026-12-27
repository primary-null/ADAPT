"""Read Shizuku's installation and server from synthetic Android output."""

import json

import pytest
from typer.testing import CliRunner

from adapt_adb import shizuku
from adapt_adb.cli import app

PACKAGE = shizuku.PACKAGE
LIST = f"pm list packages -U --user 10 {PACKAGE}"
DUMP = f"dumpsys package {PACKAGE}"
PS = "ps -A -o USER,NAME"
SDK = "getprop ro.build.version.sdk"
RELEASE = "getprop ro.build.version.release"


class Phone:
    def __init__(self):
        self.calls = []
        self.answers = {
            "am get-current-user": "10", LIST: f"package:{PACKAGE} uid:10123",
            DUMP: f"Packages:\n  Package [{PACKAGE}] (abc):\n    versionCode=123 minSdk=24\n    versionName=13.6.0.r123",
            PS: "USER    NAME\nroot    init\nshell   shizuku_server",
            SDK: "37", RELEASE: "17",
        }

    def query(self, args):
        assert args[0] == "shell"
        call = " ".join(args[1:])
        self.calls.append(call)
        answer = self.answers[call]
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()
    monkeypatch.setattr(shizuku.dev, "Session", lambda serial: fake)
    return fake


def run(*args):
    result = CliRunner().invoke(app, ["detect", "shizuku", "-s", "SERIAL", *args, "--json"])
    return result.exit_code, json.loads(result.stdout)


@pytest.mark.parametrize("owner", ["shell", "root"])
def test_running_reports_server_owner_version_and_android(phone, owner):
    phone.answers[PS] = f"USER NAME\nroot init\n{owner} shizuku_server"
    code, report = run()
    assert code == 0 and report["status"] == "running"
    assert report["installed"] is True and report["running"] is True and report["server_user"] == owner
    assert (report["version_name"], report["version_code"]) == ("13.6.0.r123", 123)
    assert (report["android_version"], report["api_level"]) == ("17", 37)
    assert report["compatibility_source"] == shizuku.ISSUE
    assert "ADAPT itself does not need Shizuku." == report["note"]
    assert report["mutations"] == [] and set(phone.calls) == set(phone.answers)


def test_stopped_has_start_advice_and_ignores_similar_process_names(phone):
    phone.answers[PS] = "USER NAME\nroot init\nshell shizuku_server_helper"
    phone.answers[SDK], phone.answers[RELEASE] = "36", "16"
    code, report = run()
    assert code == 0 and report["status"] == "stopped"
    assert report["running"] is False and report["server_user"] is None
    assert "Open the Shizuku app" in report["advice"][0]
    assert "compatibility_source" not in report
    assert set(phone.calls) == set(phone.answers)


def test_not_installed_for_current_user_skips_dump(phone):
    phone.answers[LIST] = f"package:{PACKAGE}.example uid:10124"
    phone.answers[PS] = "USER NAME\nroot init"
    code, report = run()
    assert code == 0 and report["status"] == "not_installed"
    assert report["installed"] is False and report["version_name"] is None
    assert DUMP not in phone.calls


@pytest.mark.parametrize(("command", "answer", "field"), [
    ("am get-current-user", "few users", "installed"),
    (LIST, "error in listing", "installed"),
    (DUMP, "a new package dump layout", "version_name"),
    (PS, "unexpected process layout", "running"),
    (PS, "USER NAME\nexample shizuku_server", "running"),
    (PS, "USER NAME\nroot shizuku_server\nshell shizuku_server", "running"),
    (PS, {"status": "timeout", "text": None}, "running"),
    (SDK, "API 37", "api_level"),
    (RELEASE, "new layout", "android_version"),
])
def test_unexpected_output_stays_unknown(phone, command, answer, field):
    phone.answers[command] = answer
    code, report = run()
    assert code == 2 and report["status"] == "unknown"
    assert report[field] is None and report["mutations"] == []


def test_newer_shizuku_does_not_get_old_version_advice(phone):
    phone.answers[DUMP] = phone.answers[DUMP].replace("13.6.0", "13.6.1")
    assert "compatibility_source" not in run()[1]


def test_aosp_one_space_deeper_package_fields(phone):
    phone.answers[DUMP] = phone.answers[DUMP].replace("\n  Package", "\n Package").replace("\n    version", "\n  version")
    code, report = run()
    assert code == 0 and (report["version_name"], report["version_code"]) == ("13.6.0.r123", 123)
